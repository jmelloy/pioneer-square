"""Exercise pre-accept denial through an actual ASGI server and HTTP upgrade."""

import asyncio
import json
import socket

import uvicorn
import websockets
from fastapi import FastAPI
from helpers import insert_guild, make_auth_token
from routes.websocket import router
from websockets.exceptions import InvalidStatus


async def test_real_websocket_upgrade_requires_member_credentials(client):
    _, db_url = client
    slug = "ws-real-upgrade"
    insert_guild(db_url, slug)
    token = make_auth_token(db_url)
    app = FastAPI()
    app.include_router(router)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        url = f"ws://127.0.0.1:{port}/ws/{slug}"
        for suffix in ["", "?token=invalid"]:
            try:
                async with websockets.connect(url + suffix):
                    raise AssertionError("Unauthorized upgrade succeeded")
            except InvalidStatus as error:
                assert error.response.status_code == 403
        async with websockets.connect(url + f"?token={token}") as ws:
            await ws.send('{"type":"ping"}')
            assert json.loads(await ws.recv())["type"] == "pong"
    finally:
        server.should_exit = True
        await serving
        listener.close()
