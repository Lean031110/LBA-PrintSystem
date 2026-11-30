#!/usr/bin/env python3
"""Integración efímera: API + worker + 3 impresoras virtuales.

Demuestra entrega íntegra de bytes, aislamiento por departamento, idempotencia,
recuperación tras caída y concurrencia. NO demuestra impresión física ni el
ruteo del TPV de Odoo (los documentos se encolan por la API).
"""
from __future__ import annotations
import json, os, socket, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
SERVER = REPO / "server"
sys.path.insert(0, str(SERVER))
from app.drivers.escpos_lab import EscPosLab, Expectations  # noqa: E402

TOKEN = "lba-lab-e2e-token-0123456789"
REF = f"QA-LAB-{datetime.now(timezone.utc):%Y%m%d%H%M%S}"
NOTE = f"NOTA-{REF}"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def api(port, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/v1{path}", data=data, method=method)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {}
    except (urllib.error.URLError, OSError) as e:
        return 0, {"error": str(e)}


def wait(fn, timeout, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        out = fn()
        if out:
            return out
        time.sleep(step)
    return fn()


def doc(kind, department, marker=None):
    blocks = [{"type": "text", "value": "COMANDA" if kind == "kitchen" else "LBA QA",
               "align": "center", "bold": True, "width": 2}]
    if kind == "kitchen" and department:
        blocks.append({"type": "text", "value": department, "align": "center",
                       "bold": True})
    blocks.append({"type": "text",
                   "value": (f"Pedido {REF}" if kind == "kitchen" else f"Ticket {REF}")})
    if marker:
        blocks.append({"type": "text", "value": f"#{marker}"})
    blocks.append({"type": "ruler", "char": "="})
    if kind == "kitchen":
        blocks.append({"type": "text",
                       "value": "1 x Hamburguesa QA" if department == "Cocina"
                       else "1 x Pizza QA"})
    else:
        blocks += [{"type": "text", "value": "1 x Hamburguesa QA"},
                   {"type": "text", "value": "1 x Pizza QA"},
                   {"type": "ruler", "char": "="},
                   {"type": "text", "value": "TOTAL: 24.50", "bold": True,
                    "align": "right"}]
    blocks += [{"type": "text", "value": f"   » {NOTE}"},
               {"type": "cut", "feed_before": 3}]
    return {"type": "ticket", "blocks": blocks}


def expected(key):
    if key == "cocina":
        return Expectations(order_ref=REF, department="Cocina", kind="kitchen",
                            note=NOTE, products=[("1", "Hamburguesa QA")])
    if key == "pizzeria":
        return Expectations(order_ref=REF, department="Pizzería", kind="kitchen",
                            note=NOTE, products=[("1", "Pizza QA")])
    return Expectations(order_ref=REF, kind="receipt", note=NOTE, total="24.50")


def main():
    evidence = Path(tempfile.mkdtemp(prefix="lba-lab-evidence-"))
    data_dir = Path(tempfile.mkdtemp(prefix="lba-lab-data-"))
    port = free_port()
    env = dict(os.environ, PYTHONPATH=str(SERVER), LBA_DATA_DIR=str(data_dir),
               LBA_HOST="127.0.0.1", LBA_PORT=str(port), LBA_API_TOKEN=TOKEN,
               LBA_ADMIN_PASSWORD="lab-admin", LBA_WORKER_POLL_S="0.1")
    labs = {k: EscPosLab(k, save_dir=evidence / "paper" / k)
            for k in ("cocina", "pizzeria", "recibos")}
    for k, lab in labs.items():
        lab.set_expectations(expected(k))
    procs, checks = [], []

    def check(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": str(detail)})
        print(f"[{'OK' if ok else 'FALLO'}] {name}" + ("" if ok else f" — {detail}"))

    def start(cmd):
        p = subprocess.Popen(cmd, cwd=str(SERVER), env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(p)
        return p

    try:
        subprocess.run([sys.executable, "-c",
                        "from app.database.db import init_db; init_db()"],
                       cwd=str(SERVER), env=env, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        start([sys.executable, "-m", "uvicorn", "app.main:app", "--host",
               "127.0.0.1", "--port", str(port)])
        start([sys.executable, "-m", "app.worker"])
        check("API lista", bool(wait(lambda: api(port, "GET", "/health")[0] == 200, 60)))
        printers = {}
        for k, lab in labs.items():
            code, body = api(port, "POST", "/printers", {
                "name": f"Lab {k}", "ip": "127.0.0.1", "port": lab.port,
                "profile": "simulator", "encoding": "CP850",
                "paper_width_mm": 80})
            check(f"impresora {k}", code == 201, body)
            printers[k] = body.get("id", "")

        jobs = {}
        for k in ("cocina", "pizzeria", "recibos"):
            code, body = api(port, "POST", "/jobs", {
                "printer_id": printers[k], "idempotency_key": f"{REF}-{k}",
                "origin": "api", "metadata": {"order_ref": REF},
                "document": doc("receipt" if k == "recibos" else "kitchen",
                                labs[k].profile["department"])})
            check(f"trabajo {k} aceptado", code == 202, body)
            jobs[k] = body.get("id")

        check("llegan los 3 documentos", bool(wait(
            lambda: all(len(l.documents()) >= 1 for l in labs.values()), 90)))
        for k, lab in labs.items():
            docs = lab.documents()
            check(f"{k}: un documento verificado",
                  len(docs) == 1 and docs[0].verification["ok"],
                  "; ".join(docs[0].verification["errors"]) if docs else "sin doc")
            others = {d.sha256 for o, l in labs.items() if o != k for d in l.documents()}
            check(f"{k}: sin documentos de otros",
                  bool(docs) and docs[0].sha256 not in others)
        for k, lab in labs.items():
            code, job = api(port, "GET", f"/jobs/{jobs[k]}")
            check(f"{k}: SHA-256 coincide",
                  code == 200 and lab.documents()
                  and job.get("bytes_sha256") == lab.documents()[0].sha256)
        check("los 3 comparten pedido", len({
            d.verification["identity"]["order_ref"]
            for l in labs.values() for d in l.documents()}) == 1)

        code, _ = api(port, "POST", "/jobs", {
            "printer_id": printers["cocina"],
            "idempotency_key": f"{REF}-cocina", "origin": "api",
            "document": doc("kitchen", "Cocina")})
        time.sleep(1)
        check("idempotencia 409 y sin duplicado",
              code == 409 and len(labs["cocina"].documents()) == 1)

        dead = free_port()
        code, printer = api(port, "POST", "/printers", {
            "name": "Lab recuperación", "ip": "127.0.0.1", "port": dead,
            "profile": "simulator", "encoding": "CP850"})
        code, failed = api(port, "POST", "/jobs", {
            "printer_id": printer.get("id", ""),
            "idempotency_key": f"{REF}-recovery", "origin": "api",
            "document": doc("kitchen", "Cocina")})
        fid = failed.get("id")
        state = wait(lambda: (lambda j: j if j.get("attempts", 0) >= 1 else None)(
            api(port, "GET", f"/jobs/{fid}")[1]), 90)
        check("fallo de conexión registrado y no impreso",
              bool(state) and state.get("status") in ("pending", "failed"), state)
        recovered = EscPosLab("cocina", port=dead,
                              save_dir=evidence / "paper" / "recuperacion")
        recovered.set_expectations(expected("cocina"))
        code, _ = api(port, "POST", f"/jobs/{fid}/retry")
        check("reintento aceptado", code == 200, code)
        check("recuperado y verificado", bool(wait(
            lambda: recovered.documents()
            and recovered.documents()[0].verification["ok"], 90)))

        errors = []

        def burst(key, i):
            c, _ = api(port, "POST", "/jobs", {
                "printer_id": printers[key],
                "idempotency_key": f"{REF}-b-{key}-{i}", "origin": "api",
                "document": doc("receipt" if key == "recibos" else "kitchen",
                                labs[key].profile["department"], marker=f"B{i}")})
            if c != 202:
                errors.append((key, i, c))

        base = {k: len(l.documents()) for k, l in labs.items()}
        threads = [threading.Thread(target=burst, args=(k, i))
                   for k in labs for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("30 peticiones concurrentes aceptadas", not errors, errors[:2])
        check("30 documentos sin pérdidas", bool(wait(
            lambda: all(len(l.documents()) >= base[k] + 10
                        for k, l in labs.items()), 120)))
        for k, lab in labs.items():
            batch = lab.documents()[base[k]:]
            check(f"{k}: 10 documentos únicos",
                  len(batch) == 10 and len({d.sha256 for d in batch}) == 10)

        summary = {
            "order_ref": REF, "note": NOTE,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "documents": {k: len(l.documents()) for k, l in labs.items()},
            "checks": checks, "ok": all(c["ok"] for c in checks),
            "scope": {
                "demonstrates": ["recepción íntegra por endpoint",
                                 "aislamiento por departamento",
                                 "verificación lógica del contenido",
                                 "idempotencia y recuperación",
                                 "concurrencia sin pérdida ni duplicados"],
                "does_not_demonstrate": ["impresión física",
                                         "ruteo del POS de Odoo (documentos encolados por API)",
                                         "certificación de un modelo de impresora"]}}
        (evidence / "summary.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"evidencia: {evidence}")
        print(f"{sum(1 for c in checks if c['ok'])}/{len(checks)} OK")
        return 0 if summary["ok"] else 1
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        for lab in labs.values():
            lab.close()


if __name__ == "__main__":
    sys.exit(main())
