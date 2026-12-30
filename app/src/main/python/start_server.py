import threading
import time
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


def start():
    from app import app

    def run():
        app.run(host="127.0.0.1", port=8000, threaded=True, use_reloader=False)

    t = threading.Thread(target=run, daemon=True)
    t.start()

    while True:
        time.sleep(1)
