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
	
	
	 - CWA_API_KEY=CWA-你的授權碼			//此行要更改成你的專屬中央氣象署的授權碼
	 
	 - DIFY_API_KEY=Dify 給你的API		//此行要更改成你的專屬API
     - DIFY_DATASET_ID=Dify 知識庫的ID	//此行要更改成你的專屬 ID
     - DIFY_API_BASE_URL=https://api.dify.ai/v1
	
##

## Alarm scheduling + TTS
Server-side alarms live in `alarm_server.py` (MCP tools `alarm_create`,
`alarm_list`, `alarm_delete`, `alarm_control`, `alarm_link_device`).
All times are Asia/Taipei; data and the TTS cache persist in the
`alarm-data` volume (`/data`).

```bash
curl http://localhost:8090/alarm/list
curl -X POST http://localhost:8090/alarm/create -H 'Content-Type: application/json' \
  -d '{"hour":7,"minute":30,"name":"吃藥","message":"吃血壓藥","repeat_days":"weekdays","include_weather":true}'
```

`alarm_create` returns a `device_alarm` payload: the model must pass it to
the device tool `self.alarm.create`, then call `alarm_link_device` with
the device alarm id. At trigger time the device fetches
`GET /alarm/audio/{id}.ogg` (Ogg Opus mono 16 kHz) through its notify
channel and falls back to local ringing if the fetch fails.

Set `ALARM_PUBLIC_BASE_URL` to this host's LAN IP so the ESP32 can reach
it. Optional `ALARM_NOTIFY_WEBHOOK_URL` pushes a `{"type":"notify",...}`
payload to a self-hosted XiaoZhi server at trigger time. See
`../../ALARM_README.md` for the full design.
