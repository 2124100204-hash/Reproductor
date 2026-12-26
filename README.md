# Reproductor

Reproductor de musica retro con skin Winamp 2.x. Soporta archivos locales, YouTube y Apple Music.
Proyecto educativo sin fines de lucro.

## Funciones

- Skin Winamp 2.x con LCD verde, analizador de espectro, controles 3D
- 6 temas visuales (Winamp, Default, Neon, Sunset, Forest, Minimal)
- Busqueda en YouTube Music (reproduce en el navegador, sin extraccion)
- Apple Music embed (previews de 30s sin suscripcion)
- Playlists mixtas (local + YouTube + Apple)
- Radio mode (reproduccion aleatoria continua)
- Favoritos
- PWA instalable en celular
- QR para compartir en la red local
- Stream PCM-to-MP3 para ESP32

## Uso local (tu computadora)

```bash
cd server
pip install -r requirements.txt
python main.py
```

Abre `http://localhost:8000` en tu navegador. Cualquier persona en tu WiFi puede unirse escaneando el QR.

## Deploy gratis (para que cualquiera lo use)

### Opcion 1: Render.com (recomendado)

1. Ve a [render.com](https://render.com) y crea una cuenta gratis
2. Haz clic en **New > Web Service**
3. Conecta tu repositorio de GitHub (`2124100204-hash/Reproductor`)
4. Render detecta el `render.yaml` automaticamente
5. Haz clic en **Deploy**

Tu app estara en `https://reproductor-XXXX.onrender.com`

### Opcion 2: Docker manual

```bash
cd cloud-stream
docker build -t reproductor .
docker run -p 8000:8000 reproductor
```

## Estructura

```
server/           Backend principal (FastAPI + FFmpeg)
cloud-stream/     Version lista para deploy en la nube (Docker)
src/main.cpp      Firmware ESP32 (cliente de streaming)
config.h          Configuracion WiFi del ESP32
```

## Nota legal

Proyecto educativo. No extrae ni proxy-ea streams de YouTube o Apple Music.
YouTube se reproduce via IFrame Player API del navegador.
Apple Music usa el embed oficial (previews de 30s sin suscripcion).
