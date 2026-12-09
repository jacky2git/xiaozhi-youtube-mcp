# XiaoZhi Docker YouTube Server (Phase 1)

## Install
Place this folder on your Linux Docker host, then run:
```bash
docker compose up -d --build
docker compose logs -f
```

## Test
```bash
curl http://localhost:8090/health
curl "http://localhost:8090/youtube/search?q=Jay%20Chou%20Rice%20Field"
```
Swagger UI: `http://HOST_IP:8090/docs`

## Audio stream
`GET /youtube/audio/{11-character-video-id}` streams MP3 transcoded by FFmpeg.

## Control API (state/queue scaffolding)
- `GET /youtube/status`
- `POST /youtube/queue` JSON: `{"id":"VIDEO_ID","title":"Song title","url":""}`
- `POST /youtube/next`
- `POST /youtube/pause`
- `POST /youtube/resume`

Pause/resume/next are scaffolding until connected to ESP32 playback state.

## MCP 接入點
修改 docker-compose.yml

mcp-bridge:
    build:
      context: .
      dockerfile: Dockerfile.bridge
    container_name: xiaozhi-mcp-bridge
    depends_on:
      youtube-mcp:
        condition: service_healthy
    environment:
	//  下面一行改成小智的接入點 : - MCP_ENDPOINT=wss://api.xiaozhi.me/mcp/?token=你的專屬TOKEN
      - MCP_ENDPOINT=${MCP_ENDPOINT}       //此行要更改成你的專屬TOKEN
    restart: unless-stopped
	
	
##