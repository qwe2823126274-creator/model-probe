"""See model-probe catch a delisted model, end to end, without any API key.

    pip install llm-model-probe httpx
    python examples/demo.py
    model-probe report --db demo.db

A fake OpenAI-compatible provider runs on localhost. The app calls ``gpt-demo``; then the provider drops it
from its model list and starts answering 404. model-probe notices, logs a warning and calls your callback.
"""

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

import model_probe

MODELS = {"gpt-demo", "gpt-demo-2"}


class FakeProvider(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # GET /v1/models
        self._send(200, {"data": [{"id": m} for m in sorted(MODELS)]})

    def do_POST(self):  # POST /v1/chat/completions
        model = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
        if model in MODELS:
            self._send(200, {"choices": [{"message": {"content": "hi"}}]})
        else:
            self._send(404, {"error": {"code": "model_not_found", "message": f"The model {model} does not exist"}})

    def log_message(self, *a):
        pass


def summarise(client, url):
    return client.post(url, json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}]},
                       headers={"Authorization": "Bearer sk-demo"})


def main():
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"

    model_probe.watch(db="demo.db", on_delisted=lambda ev: print("callback got:", ev))
    with httpx.Client() as client:
        print("call 1:", summarise(client, url).status_code)
        time.sleep(1)  # model-probe fetches the provider's model list in the background (the baseline)

        MODELS.discard("gpt-demo")  # the provider retires the model
        print("call 2:", summarise(client, url).status_code)
        time.sleep(1)  # the 404 makes model-probe re-check the list right away
    model_probe.unwatch()
    server.shutdown()


if __name__ == "__main__":
    main()
