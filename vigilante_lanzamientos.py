import os
import re
import json
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import requests
from rdflib import Graph, Namespace
from pywebpush import webpush, WebPushException

# ==============================================================================
# CONFIGURACIÓN (se lee de los Secrets de GitHub Actions)
# ==============================================================================
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
PUSH_SUBSCRIPTION_RAW = os.environ.get("PUSH_SUBSCRIPTION", "").strip()
VAPID_CLAIMS_EMAIL = os.environ.get("VAPID_CLAIMS_EMAIL", "mailto:escenaurbana@ucm.es").strip()
RUTA_ONTOLOGIA = os.environ.get("RUTA_ONTOLOGIA", "escena_urbana_ontology.ttl").strip()
RUTA_ESTADO = Path("estado_lanzamientos.json")

DIAS_PRIMERA_VEZ = 3        # En la 1ª ejecución solo avisa de temas de los últimos 3 días
VENTANA_DIAS_NOVEDAD = 7    # Ventana de novedades (últimos 7 días)
USER_AGENT = "EscenaUrbanaWatcher/1.0 (UCM-SBC)"

ONTO = Namespace("http://www.fdi.ucm.es/mia/sbc/ontology/")
FOREIGN_CHARS_RE = re.compile(r"[ąćęłńśźżäöüßа-яёіїє]", re.IGNORECASE)
STRICT_SPANISH_RE = re.compile(
    r"[ñ¿¡]|\b(del|los|las|por|para|como|pero|contigo|conmigo|siempre|nunca|nada|todo|toda|todos|todas|"
    r"quiero|tengo|estoy|eres|somos|cuando|donde|quien|porque|ahora|aquí|noche|vida|amor|corazón|"
    r"calle|dinero|besos|ojos|solo|sola|mejor|peor|bien|mal|hoy|mañana|ayer|sin ti|pa ti|pa mí|"
    r"ella|ellos|tú|mí|más|qué|cómo)\b",
    re.IGNORECASE,
)


def norm(texto: str) -> str:
    s = unicodedata.normalize("NFD", str(texto or "").lower())
    return "".join(ch for ch in s if not unicodedata.combining(ch)).strip()


def norm_strict(texto: str) -> str:
    return str(texto or "").lower().strip()


# ==============================================================================
# 1. LECTURA DE ARTISTAS DESDE LA ONTOLOGÍA (.ttl)
# ==============================================================================
def cargar_artistas_desde_ttl(ruta_ttl: str) -> list[dict]:
    candidatos_rutas = [ruta_ttl, f"data/{ruta_ttl}", "data/escena_urbana_ontology.ttl"]
    archivo_encontrado = next((p for p in candidatos_rutas if Path(p).exists()), None)
    if not archivo_encontrado:
        raise FileNotFoundError(f"No se encontró la ontología en: {candidatos_rutas}")

    g = Graph()
    g.parse(archivo_encontrado, format="turtle")

    for extra in ["grafo_urbano_integrado.ttl", "grafo_urbano_enriquecido.ttl", "data/grafo_urbano_enriquecido.ttl"]:
        if Path(extra).exists():
            try:
                g.parse(extra, format="turtle")
            except Exception:
                pass

    query = """
    PREFIX onto: <http://www.fdi.ucm.es/mia/sbc/ontology/>
    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    PREFIX foaf: <http://xmlns.com/foaf/0.1/>

    SELECT DISTINCT ?s ?nombre ?deezerId WHERE {
        ?s a onto:ArtistaUrbano .
        OPTIONAL { ?s rdfs:label ?l1 . }
        OPTIONAL { ?s foaf:name ?l2 . }
        BIND(COALESCE(?l1, ?l2) AS ?nombre)
        FILTER(BOUND(?nombre))
        OPTIONAL { ?s onto:deezerId ?deezerId . }
    }
    """

    artistas_map = {}
    for row in g.query(query):
        uri = str(row.s)
        nombre = str(row.nombre).strip()
        if not nombre:
            continue

        dz_id = str(row.deezerId).strip() if row.deezerId else None
        if not dz_id and "deezer.com/artist/" in uri:
            dz_id = uri.rstrip("/").split("/")[-1]

        qid = uri.rsplit("/", 1)[-1] if "wikidata.org/entity/Q" in uri else None

        clave = norm_strict(nombre)
        if clave not in artistas_map:
            artistas_map[clave] = {
                "nombre": nombre,
                "uri": uri,
                "qid": qid,
                "deezer_id": dz_id,
            }
        else:
            if dz_id and not artistas_map[clave]["deezer_id"]:
                artistas_map[clave]["deezer_id"] = dz_id
            if qid and not artistas_map[clave]["qid"]:
                artistas_map[clave]["qid"] = qid

    return list(artistas_map.values())


# ==============================================================================
# 2. RESOLUCIÓN ANTI-HOMÓNIMOS (Wikidata + iTunes España + Deezer)
# ==============================================================================
def resolver_deezer_id_wikidata(qid: str) -> str | None:
    if not qid:
        return None
    sparql = f"SELECT ?dz WHERE {{ wd:{qid} wdt:P2722 ?dz . }} LIMIT 1"
    try:
        r = requests.get(
            "https://query.wikidata.org/sparql",
            params={"query": sparql, "format": "json"},
            headers={"User-Agent": USER_AGENT},
            timeout=10,
        )
        bindings = r.json().get("results", {}).get("bindings", [])
        if bindings:
            return bindings[0]["dz"]["value"]
    except Exception:
        pass
    return None


def consultar_itunes_espana(nombre: str) -> set[str]:
    titulos = set()
    try:
        r = requests.get(
            "https://itunes.apple.com/search",
            params={"term": nombre, "country": "ES", "entity": "song", "limit": 20},
            timeout=10,
        )
        target_strict = norm_strict(nombre)
        target_norm = norm(nombre)
        for item in r.json().get("results", []):
            artist_field = item.get("artistName", "")
            creditos = [
                c.strip()
                for c in re.split(r"\s*(?:,|&|\bx\b|\bft\.?\b|\bfeat\.?\b)\s*", artist_field, flags=re.IGNORECASE)
                if c.strip()
            ]
            if (
                norm_strict(artist_field) == target_strict
                or any(norm_strict(c) == target_strict or norm(c) == target_norm for c in creditos)
            ):
                t_clean = re.sub(r"\(.*?\)|\[.*?\]", "", norm(item.get("trackName", ""))).strip()
                if len(t_clean) >= 3:
                    titulos.add(t_clean)
    except Exception:
        pass
    return titulos


def evaluar_afinidad_hispana(nombre: str, tracks_dz: list[dict], titulos_itunes_es: set[str]) -> int:
    if FOREIGN_CHARS_RE.search(nombre):
        return -500

    score = 0
    matches_itunes = 0
    foreign_tracks = 0

    for t in tracks_dz:
        raw_title = t.get("title", "")
        clean_norm = re.sub(r"\(.*?\)|\[.*?\]", "", norm(raw_title)).strip()

        if FOREIGN_CHARS_RE.search(raw_title):
            foreign_tracks += 1
            score -= 120

        if len(clean_norm) >= 3 and clean_norm in titulos_itunes_es:
            matches_itunes += 1
            score += 100

        if STRICT_SPANISH_RE.search(raw_title):
            score += 35

    if foreign_tracks > 0 and matches_itunes == 0:
        return -300

    return score


def resolver_deezer_id_seguro(artista: dict) -> str | None:
    nombre = artista["nombre"]
    target_strict = norm_strict(nombre)
    target_norm = norm(nombre)

    if artista.get("deezer_id"):
        try:
            r = requests.get(f"https://api.deezer.com/artist/{artista['deezer_id']}", timeout=10).json()
            if r.get("id") and norm(r.get("name", "")) == target_norm:
                return str(r["id"])
        except Exception:
            pass

    if artista.get("qid"):
        dz_wd = resolver_deezer_id_wikidata(artista["qid"])
        if dz_wd:
            try:
                r = requests.get(f"https://api.deezer.com/artist/{dz_wd}", timeout=10).json()
                if r.get("id") and norm(r.get("name", "")) == target_norm:
                    return str(r["id"])
            except Exception:
                pass

    candidatos = {}
    try:
        r_art = requests.get("https://api.deezer.com/search/artist", params={"q": nombre, "limit": 12}, timeout=10).json()
        for c in r_art.get("data", []):
            if c.get("id"):
                candidatos[str(c["id"])] = c
    except Exception:
        pass

    try:
        r_trk = requests.get("https://api.deezer.com/search/track", params={"q": nombre, "limit": 20}, timeout=10).json()
        for t in r_trk.get("data", []):
            posibles = [t.get("artist")] + t.get("contributors", [])
            for p in posibles:
                if p and p.get("id") and (norm_strict(p.get("name", "")) == target_strict or norm(p.get("name", "")) == target_norm):
                    candidatos.setdefault(str(p["id"]), p)
    except Exception:
        pass

    todos = list(candidatos.values())
    if not todos:
        return None

    exactos_strict = [c for c in todos if norm_strict(c.get("name", "")) == target_strict]
    exactos_norm = [c for c in todos if norm(c.get("name", "")) == target_norm]
    pool = exactos_strict or exactos_norm or todos

    if len(pool) == 1:
        return str(pool[0]["id"])

    titulos_es = consultar_itunes_espana(nombre)
    ordenados = sorted(pool, key=lambda c: c.get("nb_fan", 0))[:6]

    evaluados = []
    for cand in ordenados:
        try:
            top_dz = requests.get(f"https://api.deezer.com/artist/{cand['id']}/top", params={"limit": 6}, timeout=10).json().get("data", [])
        except Exception:
            top_dz = []
        score = evaluar_afinidad_hispana(cand.get("name", ""), top_dz, titulos_es)
        if norm_strict(cand.get("name", "")) == target_strict:
            score += 25
        fans = cand.get("nb_fan", 0)
        if 10 <= fans <= 40000:
            score += 15
        elif fans > 80000:
            score -= 20
        evaluados.append((score, -fans, str(cand["id"])))

    evaluados.sort(reverse=True)
    return evaluados[0][2]


# ==============================================================================
# 3. ENVÍO WEB PUSH NATIVO (Apple Push / FCM vía pywebpush)
# ==============================================================================
def obtener_lanzamientos_deezer(deezer_id: str) -> list[dict]:
    try:
        r = requests.get(
            f"https://api.deezer.com/artist/{deezer_id}/albums",
            params={"limit": 10},
            timeout=10,
        )
        r.raise_for_status()
        albums = r.json().get("data", [])
        albums.sort(key=lambda a: a.get("release_date", ""), reverse=True)
        return albums
    except Exception:
        return []


def enviar_web_push(titulo: str, mensaje: str, url_destino: str = "/", portada: str = "", tag: str = ""):
    if not VAPID_PRIVATE_KEY or not PUSH_SUBSCRIPTION_RAW:
        print(f"[SIMULACIÓN WEB PUSH] {titulo} -> {mensaje} ({url_destino})")
        return

    subscription_info = json.loads(PUSH_SUBSCRIPTION_RAW)
    payload = {
        "title": titulo,
        "body": mensaje,
        "icon": "/icon-192.png",
        "badge": "/icon-192.png",
        "url": url_destino,
        "tag": tag or f"urbano-{int(time.time() * 1000)}",
    }

    try:
        webpush(
            subscription_info=subscription_info,
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims={"sub": VAPID_CLAIMS_EMAIL},
            ttl=86400,
        )
        print(f"[WEB PUSH ENVIADO] {titulo}: {mensaje}")
    except WebPushException as ex:
        print(f"[ERROR WEB PUSH] {ex}")
        if ex.response is not None:
            print("Detalle servidor push:", ex.response.status_code, ex.response.text)

def filtrar_novedades_7_dias(items: list[dict], hoy) -> list[dict]:
    vigentes = {}
    for item in items:
        alb_id = str(item.get("album_id", "")).strip()
        fecha_str = str(item.get("fecha", "")).strip()
        if not alb_id or not fecha_str:
            continue
        try:
            fecha_lanz = datetime.strptime(fecha_str, "%Y-%m-%d").date()
            antiguedad_dias = (hoy - fecha_lanz).days
        except ValueError:
            continue

        if 0 <= antiguedad_dias <= VENTANA_DIAS_NOVEDAD:
            vigentes[alb_id] = {
                "album_id": alb_id,
                "artista": str(item.get("artista", "")).strip(),
                "titulo": str(item.get("titulo", "Nuevo tema")).strip(),
                "tipo": str(item.get("tipo", "lanzamiento")).strip(),
                "fecha": fecha_str,
            }

    return sorted(vigentes.values(), key=lambda x: (x["fecha"], x["album_id"]), reverse=True)


def main():
    hoy = datetime.now(timezone.utc).date()
    primera_ejecucion = not RUTA_ESTADO.exists()

    if RUTA_ESTADO.exists():
        estado = json.loads(RUTA_ESTADO.read_text(encoding="utf-8"))
    else:
        estado = {"artistas": {}, "novedades_recientes": [], "ultima_revision": None}

    estado.setdefault("artistas", {})
    novedades_map = {
        str(x.get("album_id", "")): x
        for x in estado.get("novedades_recientes", [])
        if x.get("album_id")
    }

    artistas_ttl = cargar_artistas_desde_ttl(RUTA_ONTOLOGIA)
    print(f"Artistas cargados desde la ontología: {len(artistas_ttl)}")

    novedades_encontradas = 0

    for art in artistas_ttl:
        nombre = art["nombre"]
        clave = norm_strict(nombre)
        reg = estado["artistas"].get(clave, {"nombre": nombre, "deezer_id": None, "albums_vistos": []})

        dz_id = reg.get("deezer_id") or resolver_deezer_id_seguro(art)
        if not dz_id:
            continue

        reg["deezer_id"] = dz_id
        albums = obtener_lanzamientos_deezer(dz_id)
        if not albums:
            estado["artistas"][clave] = reg
            continue

        vistos = set(str(x) for x in reg.get("albums_vistos", []))

        for alb in albums:
            alb_id = str(alb.get("id", ""))
            fecha_str = alb.get("release_date", "")
            if not alb_id:
                continue

            tipo_raw = alb.get("record_type", "single")
            tipo_es = {"single": "single", "ep": "EP", "album": "álbum"}.get(tipo_raw, "lanzamiento")
            titulo_alb = alb.get("title", "Nuevo tema")

            try:
                fecha_lanz = datetime.strptime(fecha_str, "%Y-%m-%d").date()
                antiguedad_dias = (hoy - fecha_lanz).days
            except ValueError:
                antiguedad_dias = 999

            # Mantener en el histórico de 7 días cualquier estreno de la última semana
            if 0 <= antiguedad_dias <= VENTANA_DIAS_NOVEDAD:
                novedades_map[alb_id] = {
                    "album_id": alb_id,
                    "artista": nombre,
                    "titulo": titulo_alb,
                    "tipo": tipo_es,
                    "fecha": fecha_str,
                }

            if alb_id in vistos:
                continue

            vistos.add(alb_id)

            umbral_dias = DIAS_PRIMERA_VEZ if primera_ejecucion else VENTANA_DIAS_NOVEDAD
            if 0 <= antiguedad_dias <= umbral_dias:
                ruta_relativa = f"/?album_id={requests.utils.quote(alb_id)}&artista={requests.utils.quote(nombre)}"

                enviar_web_push(
                    titulo=f"🔥 Nuevo {tipo_es} de {nombre}",
                    mensaje=f"{titulo_alb} ({fecha_str})",
                    url_destino=ruta_relativa,
                    tag=f"album-{alb_id}",
                )
                novedades_encontradas += 1
                time.sleep(1.5)

        reg["albums_vistos"] = sorted(vistos)
        estado["artistas"][clave] = reg
        time.sleep(0.15)

    estado["novedades_recientes"] = filtrar_novedades_7_dias(list(novedades_map.values()), hoy)
    estado["ultima_revision"] = datetime.now(timezone.utc).isoformat()
    RUTA_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")

    if primera_ejecucion and novedades_encontradas == 0:
        enviar_web_push(
            titulo="🎧 Radar musical activado",
            mensaje=f"Vigilando {len(artistas_ttl)} artistas de tu ontología. Te avisaré en cuanto saquen tema nuevo.",
            url_destino="/",
        )

    print(f"Revisión completada. Novedades notificadas: {novedades_encontradas}")


if __name__ == "__main__":
    main()
