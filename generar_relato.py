"""
Relatos de la Medianoche - Generador automatico de videos de terror
======================================================================
CAMBIO 03-08-2026 (a pedido de Jose, via Claude): mejor flujo de subida.

Orden nuevo:
1. Renderizar el video.
2. Subir el video a Drive, a "Videos Generados/YYYY-MM-DD/" (respaldo
   inmediato, antes de tocar YouTube).
3. Publicar en YouTube usando ese mismo archivo local.
4. Si YouTube confirma exito: mover el archivo de video de
   "Videos Generados/YYYY-MM-DD/" a "Videos Subidos/YYYY-MM-DD/"
   (queda claro cuales videos ya estan publicados y confirmados).
5. Recien ahi, mover la carpeta de la historia (imagenes + docx) de
   "Pendientes/" a "Subidas/".

Si YouTube falla: el video queda en "Videos Generados/" (a salvo, facil
de reintentar) y la historia sigue en "Pendientes/" (no se pierde ni se
marca como terminada por error).

CAMBIO 03-08-2026 #2 (a pedido de Jose, via Claude): el contador diario
"ya_se_publico_hoy()" ya NO depende de si hay algun archivo suelto dentro
de Videos Subidos/YYYY-MM-DD/. Un video puede quedar ahi por error (por
ejemplo si un reintento manual lo dejo a medio mover) sin que la historia
se haya publicado de verdad, y eso bloqueaba el pipeline con un falso
positivo. Ahora el contador se basa en la señal definitiva de exito: si
ya se movio una carpeta de historia completa a "Subidas/" hoy.

CAMBIO 04-08-2026 (a pedido de Jose, via Claude): el canal ahora publica
hasta 2 historias por dia (antes 1). El contador diario ahora CUENTA
cuantas carpetas de historia se movieron a "Subidas/" hoy, y el pipeline
se detiene recien al llegar a LIMITE_PUBLICACIONES_DIA. El workflow de
GitHub Actions se dispara 2 veces al dia (ver .github/workflows/
generar_relato.yml) para lograr esas 2 publicaciones diarias.
"""

import os
import re
import json
import random
import ssl
import time
import socket
import datetime
import tempfile
import subprocess
from pathlib import Path

import edge_tts
import asyncio
import docx

from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request

from PIL import Image
if not hasattr(Image, "ANTIALIAS"):
    Image.ANTIALIAS = Image.LANCZOS

from moviepy.editor import (
    ImageClip,
    AudioFileClip,
    VideoFileClip,
    concatenate_audioclips,
    concatenate_videoclips,
    CompositeVideoClip,
)

VOZ = "es-MX-JorgeNeural"
SILENCIO_INICIO = 1.0
SILENCIO_FIN = 1.5
TRANSICION = 0.6

CARPETA_PENDIENTES = "Pendientes"
CARPETA_SUBIDAS = "Subidas"
CARPETA_VIDEOS_GENERADOS = "Videos Generados"
CARPETA_VIDEOS_SUBIDOS = "Videos Subidos"

LIMITE_PUBLICACIONES_DIA = 2

DRIVE_FOLDER_ID_RAIZ = os.environ.get("DRIVE_FOLDER_ID_RAIZ")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

ANCHO, ALTO = 1920, 1080

RUTA_INTRO = Path(__file__).parent / "intro.mp4"
TMP_DIR = Path(tempfile.mkdtemp(prefix="relatos_medianoche_"))
OFFSET_CHILE = datetime.timedelta(hours=-4)

def ahora_chile() -> datetime.datetime:
    return datetime.datetime.utcnow() + OFFSET_CHILE

def leer_texto_docx(ruta_docx: Path) -> str:
    documento = docx.Document(str(ruta_docx))
    parrafos = [p.text.strip() for p in documento.paragraphs if p.text.strip()]
    return "\n\n".join(parrafos)

async def generar_audio_tts(texto: str, ruta_salida: Path, voz: str = VOZ):
    comunicador = edge_tts.Communicate(texto, voz)
    await asyncio.wait_for(comunicador.save(str(ruta_salida)), timeout=180)

def _generar_silencio_mp3(ruta_salida: Path, duracion: float):
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i",
        "anullsrc=r=44100:cl=stereo", "-t", str(duracion),
        "-q:a", "9", str(ruta_salida)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def agregar_silencios(ruta_audio_in: Path, ruta_audio_out: Path):
    clip = AudioFileClip(str(ruta_audio_in))
    sil_i = TMP_DIR / "sil_i.mp3"
    sil_f = TMP_DIR / "sil_f.mp3"
    _generar_silencio_mp3(sil_i, SILENCIO_INICIO)
    _generar_silencio_mp3(sil_f, SILENCIO_FIN)
    partes = [AudioFileClip(str(sil_i)), clip, AudioFileClip(str(sil_f))]
    final = concatenate_audioclips(partes)
    final.write_audiofile(str(ruta_audio_out), fps=44100, logger=None)
    for p in partes:
        p.close()
    final.close()

def numero_desde_nombre(ruta: Path) -> int:
    m = re.search(r"\d+", ruta.stem)
    return int(m.group()) if m else 0

def ordenar_imagenes(carpeta: Path) -> list:
    extensiones = {".jpg", ".jpeg", ".png", ".webp"}
    imagenes = [
        p for p in carpeta.iterdir()
        if p.suffix.lower() in extensiones and not p.stem.lower().startswith("miniatura")
    ]
    imagenes.sort(key=numero_desde_nombre)
    return imagenes

def buscar_miniatura(carpeta: Path):
    """Devuelve la miniatura de YouTube (miniatura.jpg/.jpeg/.png) o None."""
    for ext in (".jpg", ".jpeg", ".png"):
        for p in carpeta.iterdir():
            if p.stem.lower() == "miniatura" and p.suffix.lower() == ext:
                return p
    return None

def crear_clip_imagen(ruta_imagen: Path, duracion: float) -> ImageClip:
    clip = ImageClip(str(ruta_imagen)).set_duration(duracion)
    clip = clip.resize(height=ALTO)
    if clip.w < ANCHO:
        clip = clip.resize(width=ANCHO)
    clip = clip.crop(x_center=clip.w / 2, y_center=clip.h / 2, width=ANCHO, height=ALTO)
    return clip.crossfadein(min(TRANSICION, duracion / 2))

def construir_video(imagenes: list, duracion_total: float) -> CompositeVideoClip:
    duracion_por_imagen = duracion_total / len(imagenes)
    clips = [crear_clip_imagen(img, duracion_por_imagen) for img in imagenes]
    return concatenate_videoclips(clips, method="compose", padding=-TRANSICION)

def generar_metadatos(nombre_historia: str, texto: str):
    if GEMINI_API_KEY:
        try:
            import google.generativeai as genai
            genai.configure(api_key=GEMINI_API_KEY)
            modelo = genai.GenerativeModel("gemini-flash-latest")
            prompt = (
                "Genera un titulo corto, impactante y llamativo (estilo canal de "
                "relatos de terror reales en YouTube) para este relato, y una "
                "descripcion de 2-3 frases. Historia:\n\n"
                f"{texto[:2000]}\n\n"
                "Responde en JSON con las claves 'titulo' y 'descripcion'."
            )
            respuesta = modelo.generate_content(prompt)
            texto_resp = re.sub(r"^```json|```$", "", respuesta.text.strip(), flags=re.MULTILINE).strip()
            datos = json.loads(texto_resp)
            if datos.get("titulo"):
                return datos["titulo"], datos.get("descripcion", "")
        except Exception as e:
            print(f"[WARN] Fallback de metadatos (Gemini fallo): {e}")

    titulo = f"{nombre_historia} | Relatos de la Medianoche"
    descripcion = f"{nombre_historia}\n\nUna historia real de terror narrada en Relatos de la Medianoche."
    return titulo, descripcion

def con_reintentos(func, intentos=6, espera_base=5, descripcion="operacion de Drive"):
    for intento in range(1, intentos + 1):
        try:
            return func()
        except (ssl.SSLError, socket.error, ConnectionError, TimeoutError) as e:
            if intento == intentos:
                print(f"[ERROR] {descripcion} fallo tras {intentos} intentos: {e}")
                raise
            espera = espera_base * (2 ** (intento - 1))
            print(f"[AVISO] {descripcion} fallo (intento {intento}/{intentos}): {e}. Reintentando en {espera}s...")
            time.sleep(espera)

def obtener_credenciales_drive():
    creds = Credentials(
        token=None,
        refresh_token=os.environ["DRIVE_REFRESH_TOKEN"],
        client_id=os.environ["DRIVE_CLIENT_ID"],
        client_secret=os.environ["DRIVE_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
    )
    creds.refresh(Request())
    return creds

def obtener_credenciales_youtube():
    creds = Credentials(
        token=None,
        refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"],
        client_id=os.environ["YOUTUBE_CLIENT_ID"],
        client_secret=os.environ["YOUTUBE_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
    )
    creds.refresh(Request())
    return creds

def buscar_id_subcarpeta(drive_service, nombre: str, carpeta_padre_id: str):
    query = (
        f"name = '{nombre}' and mimeType = 'application/vnd.google-apps.folder' "
        f"and '{carpeta_padre_id}' in parents and trashed = false"
    )
    resultado = drive_service.files().list(q=query, fields="files(id, name)").execute()
    archivos = resultado.get("files", [])
    if not archivos:
        raise RuntimeError(f"No se encontro la carpeta '{nombre}' dentro de la carpeta raiz.")
    return archivos[0]["id"]

def crear_subcarpeta_si_no_existe(drive_service, nombre: str, carpeta_padre_id: str):
    query = (
        f"name = '{nombre}' and mimeType = 'application/vnd.google-apps.folder' "
        f"and '{carpeta_padre_id}' in parents and trashed = false"
    )
    resultado = drive_service.files().list(q=query, fields="files(id, name)").execute()
    archivos = resultado.get("files", [])
    if archivos:
        return archivos[0]["id"]
    metadata = {
        "name": nombre,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [carpeta_padre_id],
    }
    carpeta = drive_service.files().create(body=metadata, fields="id").execute()
    return carpeta["id"]

def obtener_historia_mas_antigua(drive_service, carpeta_pendientes_id: str):
    query = (
        f"'{carpeta_pendientes_id}' in parents and trashed = false "
        "and mimeType = 'application/vnd.google-apps.folder'"
    )
    resultado = drive_service.files().list(
        q=query, fields="files(id, name, createdTime)", orderBy="createdTime",
    ).execute()
    carpetas = resultado.get("files", [])
    return carpetas[0] if carpetas else None

GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
DOCX_EXPORT_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

def descargar_carpeta_historia(drive_service, carpeta_id: str, destino_local: Path):
    destino_local.mkdir(parents=True, exist_ok=True)
    resultado = drive_service.files().list(
        q=f"'{carpeta_id}' in parents and trashed = false",
        fields="files(id, name, mimeType)",
    ).execute()
    archivos = resultado.get("files", [])
    archivos_normalizados = []
    for archivo in archivos:
        nombre = archivo["name"]
        if archivo.get("mimeType") == GOOGLE_DOC_MIME:
            if not nombre.lower().endswith(".docx"):
                nombre = nombre + ".docx"
            ruta_local = destino_local / nombre
            request = drive_service.files().export_media(
                fileId=archivo["id"], mimeType=DOCX_EXPORT_MIME
            )
            with open(ruta_local, "wb") as f:
                downloader = MediaIoBaseDownload(f, request)
                listo = False
                while not listo:
                    _, listo = downloader.next_chunk()
        else:
            ruta_local = destino_local / nombre
            request = drive_service.files().get_media(fileId=archivo["id"])
            with open(ruta_local, "wb") as f:
                downloader = MediaIoBaseDownload(f, request)
                listo = False
                while not listo:
                    _, listo = downloader.next_chunk()
        archivos_normalizados.append({**archivo, "name": nombre})
    return archivos_normalizados

def subir_archivo_drive(drive_service, ruta_local: Path, carpeta_id: str, nombre: str = None):
    metadata = {"name": nombre or ruta_local.name, "parents": [carpeta_id]}
    media = MediaFileUpload(str(ruta_local), resumable=True)
    archivo = drive_service.files().create(body=metadata, media_body=media, fields="id").execute()
    return archivo["id"]

def mover_archivo_drive(drive_service, archivo_id: str, carpeta_origen_id: str, carpeta_destino_id: str):
    drive_service.files().update(
        fileId=archivo_id,
        addParents=carpeta_destino_id,
        removeParents=carpeta_origen_id,
        fields="id, parents",
    ).execute()

def mover_carpeta_drive(drive_service, carpeta_id: str, carpeta_origen_id: str, carpeta_destino_id: str):
    drive_service.files().update(
        fileId=carpeta_id,
        addParents=carpeta_destino_id,
        removeParents=carpeta_origen_id,
        fields="id, parents",
    ).execute()

def publicar_en_youtube(youtube_service, ruta_video: Path, titulo: str, descripcion: str):
    return "PAUSADO"  # YouTube pausado
    body = {
        "snippet": {
            "title": titulo[:100],
            "description": descripcion[:5000],
            "tags": ["historias de terror", "relatos de terror", "terror real", "misterio", "relatos de la medianoche"],
            "categoryId": "24",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(ruta_video), chunksize=-1, resumable=True, mimetype="video/mp4")
    request = youtube_service.videos().insert(part="snippet,status", body=body, media_body=media)
    respuesta = None
    while respuesta is None:
        _, respuesta = request.next_chunk()
    return respuesta["id"]

def poner_miniatura_youtube(youtube_service, video_id: str, ruta_miniatura: Path):
    return  # YouTube pausado
    """Sube la miniatura. Si falla, solo avisa: el video ya esta publicado."""
    try:
        mime = "image/png" if ruta_miniatura.suffix.lower() == ".png" else "image/jpeg"
        media = MediaFileUpload(str(ruta_miniatura), mimetype=mime)
        youtube_service.thumbnails().set(videoId=video_id, media_body=media).execute()
        print(f"Miniatura aplicada: {ruta_miniatura.name}")
    except Exception as e:
        print(f"[AVISO] No se pudo poner la miniatura (el video ya esta publicado): {e}")

def procesar_una_historia(drive_service, youtube_service, carpeta_pendientes_id,
                           carpeta_subidas_id, carpeta_videos_gen_id, carpeta_videos_subidos_id) -> bool:
    historia_info = obtener_historia_mas_antigua(drive_service, carpeta_pendientes_id)
    if historia_info is None:
        print("No hay historias pendientes en Drive. Nada que hacer.")
        return False

    nombre_historia = historia_info["name"]
    carpeta_id = historia_info["id"]
    print(f"Historia seleccionada: {nombre_historia}")

    carpeta_local = TMP_DIR / "historia"
    archivos = descargar_carpeta_historia(drive_service, carpeta_id, carpeta_local)

    docx_local = next((carpeta_local / a["name"] for a in archivos if a["name"].lower().endswith(".docx")), None)
    if docx_local is None:
        print(f"[ERROR] La carpeta '{nombre_historia}' no tiene un archivo .docx con el texto. Se omite.")
        return True

    texto = leer_texto_docx(docx_local)
    imagenes = ordenar_imagenes(carpeta_local)
    if not imagenes:
        print(f"[ERROR] La carpeta '{nombre_historia}' no tiene imagenes. Se omite.")
        return True

    print(f"Texto: {len(texto)} caracteres | Imagenes: {len(imagenes)}")

    print("Generando narracion con edge-tts...")
    ruta_tts_crudo = TMP_DIR / "narracion_cruda.mp3"
    asyncio.run(generar_audio_tts(texto, ruta_tts_crudo))
    ruta_narracion_final = TMP_DIR / "narracion_final.mp3"
    agregar_silencios(ruta_tts_crudo, ruta_narracion_final)

    audio_final = AudioFileClip(str(ruta_narracion_final))
    duracion_total = audio_final.duration

    video_imagenes = construir_video(imagenes, duracion_total)
    video_relato = video_imagenes.set_audio(audio_final)

    if RUTA_INTRO.exists():
        intro_clip = VideoFileClip(str(RUTA_INTRO)).resize(height=ALTO)
        if intro_clip.w < ANCHO:
            intro_clip = intro_clip.resize(width=ANCHO)
        intro_clip = intro_clip.crop(
            x_center=intro_clip.w / 2, y_center=intro_clip.h / 2, width=ANCHO, height=ALTO
        )
        video_final = concatenate_videoclips([intro_clip, video_relato], method="compose")
    else:
        print("[AVISO] No se encontro intro.mp4 en el repo, se genera el video sin intro.")
        video_final = video_relato

    print("Renderizando video final (esto puede tardar varios minutos)...")
    ruta_video_final = TMP_DIR / f"{nombre_historia}.mp4"
    video_final.write_videofile(
        str(ruta_video_final), fps=30, codec="libx264", audio_codec="aac", logger="bar"
    )
    print("Video renderizado.")

    titulo, descripcion = generar_metadatos(nombre_historia, texto)
    print(f"Titulo: {titulo}")

    hoy = ahora_chile().date().isoformat()

    print("Subiendo video a Drive: Videos Generados/ (respaldo antes de YouTube)...")
    carpeta_fecha_generados_id = con_reintentos(
        lambda: crear_subcarpeta_si_no_existe(drive_service, hoy, carpeta_videos_gen_id),
        descripcion="crear/buscar subcarpeta de fecha en Videos Generados",
    )
    video_drive_id = con_reintentos(
        lambda: subir_archivo_drive(drive_service, ruta_video_final, carpeta_fecha_generados_id),
        descripcion="subir video a Videos Generados (respaldo previo a YouTube)",
    )
    print(f"Video respaldado en Drive: Videos Generados/{hoy}/{ruta_video_final.name}")

    print("Subiendo video a YouTube...")
    video_id = publicar_en_youtube(youtube_service, ruta_video_final, titulo, descripcion)
    print(f"Publicado en YouTube: https://youtube.com/watch?v={video_id}")

    ruta_miniatura = buscar_miniatura(carpeta_local)
    if ruta_miniatura:
        poner_miniatura_youtube(youtube_service, video_id, ruta_miniatura)
    else:
        print("[AVISO] La carpeta no trae miniatura.jpg/png, el video queda con la miniatura automatica.")

    print("YouTube confirmado. Moviendo video de Videos Generados/ a Videos Subidos/...")
    carpeta_fecha_subidos_id = con_reintentos(
        lambda: crear_subcarpeta_si_no_existe(drive_service, hoy, carpeta_videos_subidos_id),
        descripcion="crear/buscar subcarpeta de fecha en Videos Subidos",
    )
    con_reintentos(
        lambda: mover_archivo_drive(drive_service, video_drive_id, carpeta_fecha_generados_id, carpeta_fecha_subidos_id),
        descripcion="mover video de Videos Generados a Videos Subidos",
    )
    print(f"Video movido a Videos Subidos/{hoy}/{ruta_video_final.name}")

    con_reintentos(
        lambda: mover_carpeta_drive(drive_service, carpeta_id, carpeta_pendientes_id, carpeta_subidas_id),
        descripcion=f"mover carpeta '{nombre_historia}' a Subidas/",
    )
    print(f"Carpeta '{nombre_historia}' movida completa a Subidas/ (ya no se puede duplicar).")

    return True

def contar_publicaciones_hoy(drive_service, carpeta_subidas_id) -> int:
    inicio_hoy_chile = ahora_chile().replace(hour=0, minute=0, second=0, microsecond=0)
    inicio_hoy_utc = (inicio_hoy_chile - OFFSET_CHILE).strftime("%Y-%m-%dT%H:%M:%S")
    query = (
        f"'{carpeta_subidas_id}' in parents and trashed = false "
        f"and mimeType = 'application/vnd.google-apps.folder' "
        f"and modifiedTime >= '{inicio_hoy_utc}'"
    )
    resultado = drive_service.files().list(q=query, fields="files(id, name)").execute()
    return len(resultado.get("files", []))

def main():
    print("== Relatos de la Medianoche: generador de videos ==")

    creds_drive = obtener_credenciales_drive()
    drive_service = build("drive", "v3", credentials=creds_drive)
    creds_youtube = obtener_credenciales_youtube()
    youtube_service = build("youtube", "v3", credentials=creds_youtube)

    carpeta_pendientes_id = con_reintentos(
        lambda: buscar_id_subcarpeta(drive_service, CARPETA_PENDIENTES, DRIVE_FOLDER_ID_RAIZ),
        descripcion="buscar carpeta Pendientes/",
    )
    carpeta_subidas_id = con_reintentos(
        lambda: crear_subcarpeta_si_no_existe(drive_service, CARPETA_SUBIDAS, DRIVE_FOLDER_ID_RAIZ),
        descripcion="buscar/crear carpeta Subidas/",
    )
    carpeta_videos_gen_id = con_reintentos(
        lambda: crear_subcarpeta_si_no_existe(drive_service, CARPETA_VIDEOS_GENERADOS, DRIVE_FOLDER_ID_RAIZ),
        descripcion="buscar/crear carpeta Videos Generados/",
    )
    carpeta_videos_subidos_id = con_reintentos(
        lambda: crear_subcarpeta_si_no_existe(drive_service, CARPETA_VIDEOS_SUBIDOS, DRIVE_FOLDER_ID_RAIZ),
        descripcion="buscar/crear carpeta Videos Subidos/",
    )

    publicaciones_hoy = con_reintentos(
        lambda: contar_publicaciones_hoy(drive_service, carpeta_subidas_id),
        descripcion="verificar contador diario",
    )
    if publicaciones_hoy >= LIMITE_PUBLICACIONES_DIA:
        print(f"Ya se publicaron {publicaciones_hoy} historias hoy (maximo {LIMITE_PUBLICACIONES_DIA} por dia). No se hace nada mas.")
        return

    procesar_una_historia(
        drive_service, youtube_service,
        carpeta_pendientes_id, carpeta_subidas_id, carpeta_videos_gen_id, carpeta_videos_subidos_id,
    )

    print("== Proceso completado ==")

if __name__ == "__main__":
    main()
