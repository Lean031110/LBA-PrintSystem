"""Laboratorio de impresoras virtuales ESC/POS por departamento.

Este módulo sustituye al simulador global (``app.drivers.simulator``) para las
pruebas de integración de varios departamentos. Cada instancia es un endpoint
TCP independiente con su propio estado (no hay variables globales compartidas),
su propio perfil y su propio ``papel`` en disco:

    cocina    → puerto configurable, debe recibir solo comandas de cocina
    pizzeria  → puerto configurable, debe recibir solo comandas de pizzería
    recibos   → puerto configurable, debe recibir solo recibos de cliente

Qué demuestra y qué NO demuestra
--------------------------------
Demuestra que los bytes ESC/POS transmitidos por el servidor LBA llegaron
íntegros a un endpoint TCP concreto, que el documento contiene la identidad
esperada (pedido, departamento, tipo, productos, notas, totales) y que se
puede reconstruir su texto. **No demuestra impresión física**: un endpoint
virtual solo verifica la transmisión y el contenido lógico.

Verificación
------------
``verify_document`` comprueba, sobre los bytes reales:

* documento no vacío (la inicialización ``ESC @`` se avisa si falta);
* comandos ESC/POS reconocidos (codepage, corte, código de barras, QR…);
* texto reconstruible sin caracteres de reemplazo (codificación correcta);
* presencia de los marcadores esperados (pedido, departamento, tipo, nota,
  productos y total) mediante ``Expectations``;
* corte de papel presente.

Limitaciones del parser: es un subconjunto de ESC/POS (texto, ESC t, ESC a,
ESC E, ESC d, ESC J, GS V, GS k, GS ( k, GS v 0, ESC *). Los comandos
desconocidos se consumen sin interpretarse y se registran como
``unknown_escape`` para que una prueba pueda detectarlos.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import re
import socket
import socketserver
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from app.services import preview

log = logging.getLogger("lba.escpos_lab")

FAULT_MODES = ("none", "offline", "slow", "reject", "truncate", "corrupt")

#: Perfiles de departamento usados por el laboratorio de integración.
PROFILE_DEFINITIONS: dict[str, dict] = {
    "cocina": {
        "key": "cocina",
        "label": "Cocina",
        "document_kind": "kitchen",
        "department": "Cocina",
        "columns": 48,
    },
    "pizzeria": {
        "key": "pizzeria",
        "label": "Pizzería",
        "document_kind": "kitchen",
        "department": "Pizzería",
        "columns": 48,
    },
    "recibos": {
        "key": "recibos",
        "label": "Recibos de cliente",
        "document_kind": "receipt",
        "department": None,
        "columns": 48,
    },
}


# --------------------------------------------------------------- parser ESC/POS

_CONTROL_NAMES = {
    0x40: "init",
    0x74: "codepage",
    0x61: "align",
    0x45: "bold",
    0x64: "feed_lines",
    0x4A: "feed_dots",
    0x21: "font_size",
}


def scan_commands(blob: bytes) -> list[dict]:
    """Inventario de comandos ESC/POS reconocidos, con su offset."""
    commands: list[dict] = []
    unknown: list[int] = []
    i, n = 0, len(blob)
    while i < n:
        b = blob[i]
        if b == 0x1B and i + 1 < n:
            c = blob[i + 1]
            name = _CONTROL_NAMES.get(c)
            if c == 0x40:                                   # ESC @
                commands.append({"offset": i, "name": "init"})
                i += 2
                continue
            if c == 0x74 and i + 2 < n:                     # ESC t n
                commands.append({"offset": i, "name": "codepage",
                                 "value": blob[i + 2]})
                i += 3
                continue
            if c in (0x61, 0x45, 0x64, 0x4A, 0x21) and i + 2 < n:
                commands.append({"offset": i, "name": name,
                                 "value": blob[i + 2]})
                i += 3
                continue
            if c == 0x2A and i + 4 < n:                     # ESC * bit image
                width = blob[i + 3] + (blob[i + 4] << 8)
                commands.append({"offset": i, "name": "bit_image"})
                i += 5 + width * (blob[i + 2] + 1)
                continue
            unknown.append(c)
            i += 2
            continue
        if b == 0x1D and i + 1 < n:
            c = blob[i + 1]
            if c == 0x56:                                   # GS V cut
                commands.append({"offset": i, "name": "cut"})
                i += 2
                if i < n and blob[i] == 66:
                    i += 3
                elif i < n and blob[i] in (0, 1, 48, 49):
                    i += 1
                continue
            if c == 0x6B and i + 2 < n:                     # GS k barcode
                cmd_len = blob[i + 2]
                commands.append({"offset": i, "name": "barcode"})
                i += 3 + cmd_len
                continue
            if c == 0x28 and i + 4 < n:                     # GS ( k
                length = blob[i + 3] + (blob[i + 4] << 8)
                if i + 5 < n and blob[i + 5] == 0x6B:
                    commands.append({"offset": i, "name": "qr"})
                else:
                    commands.append({"offset": i, "name": "gs_paren"})
                i = min(n, i + 5 + length)
                continue
            if c == 0x76 and i + 6 < n and blob[i + 2] in (0x30, 0x31, 0x00, 0x01):
                width = blob[i + 3] + (blob[i + 4] << 8)
                height = blob[i + 5] + (blob[i + 6] << 8)
                commands.append({"offset": i, "name": "raster_image"})
                i += 7 + width * height
                continue
            unknown.append(c)
            i += 2
            continue
        i += 1
    if unknown:
        commands.append({"offset": None, "name": "unknown_escape",
                         "count": len(unknown),
                         "bytes": sorted(set(unknown))[:16]})
    return commands


_ORDER_PATTERNS = (
    re.compile(r"^#PEDIDO[:\s]+(?P<ref>\S+)", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^(?:PEDIDO|PEDIDO N[º°]|ORDER)[:\s]+(?P<ref>\S+)",
               re.MULTILINE | re.IGNORECASE),
    re.compile(r"^(?:Ticket|TICKET)[:\s]+(?P<ref>\S+)", re.MULTILINE),
)
_TOTAL_RE = re.compile(r"^(?:TOTAL|TOTAL A PAGAR)[:\s]+(?P<total>[0-9.,]+)",
                       re.MULTILINE | re.IGNORECASE)
_NOTE_RE = re.compile(r"(?:»|NOTA[:\s]+)(?P<note>[^\n]{1,200})",
                      re.IGNORECASE)
_PRODUCT_RE = re.compile(r"^(?P<qty>\d+(?:[.,]\d+)?)\s*x\s+(?P<name>[^\n]{1,120})$",
                         re.MULTILINE)


def _decode_line(raw: bytes, codec: str) -> str:
    try:
        return raw.decode(codec, errors="strict")
    except UnicodeDecodeError:
        return raw.decode(codec, errors="replace")


def decode_text(blob: bytes, codec: str = "cp850") -> tuple[str, int]:
    """Texto reconstruido + número de caracteres no decodificables."""
    text = preview.render_preview(blob, codec=codec)
    return text, text.count("\ufffd")


def extract_identity(text: str) -> dict:
    """Identidad lógica extraída del contenido impreso (no solo bytes)."""
    order_ref = None
    for pattern in _ORDER_PATTERNS:
        match = pattern.search(text)
        if match:
            order_ref = match.group("ref").strip(" .:;")
            break
    total_match = _TOTAL_RE.search(text)
    note_match = _NOTE_RE.search(text)
    products = [
        {"qty": m.group("qty"), "name": m.group("name").strip(" .")}
        for m in _PRODUCT_RE.finditer(text)
    ]
    lines = [line.strip() for line in text.splitlines()]
    department = None
    for line in lines:
        for name in ("Cocina", "Pizzería", "Pizzeria"):
            if line == name:
                department = "Pizzería" if name.startswith("Pizzer") else name
                break
        if department:
            break
    kind = None
    joined = text.upper()
    if "COMANDA" in joined:
        kind = "kitchen"
    elif "TICKET" in joined or "RECIBO" in joined:
        kind = "receipt"
    return {
        "order_ref": order_ref,
        "department": department,
        "kind": kind,
        "notes": [note_match.group("note").strip()] if note_match else [],
        "products": products,
        "total": total_match.group("total") if total_match else None,
        "lines": len([line for line in lines if line]),
    }


@dataclass
class Expectations:
    """Qué debe contener el documento para considerarse verificado."""

    order_ref: Optional[str] = None
    department: Optional[str] = None
    kind: Optional[str] = None
    note: Optional[str] = None
    total: Optional[str] = None
    products: list[tuple[str, str]] = field(default_factory=list)
    require_cut: bool = True
    require_codepage: bool = True

    def describe(self) -> dict:
        data = asdict(self)
        data["products"] = [list(item) for item in self.products]
        return data


@dataclass
class Verification:
    ok: bool
    errors: list[str]
    warnings: list[str]
    identity: dict
    commands: list[dict]
    undecodable_chars: int

    def describe(self) -> dict:
        return asdict(self)


def verify_document(blob: bytes, expectations: Expectations | None = None,
                    codec: str = "cp850") -> Verification:
    """Valida contenido lógico, comandos y codificación de un documento."""
    expectations = expectations or Expectations()
    errors: list[str] = []
    warnings: list[str] = []
    commands = scan_commands(blob)

    if not blob:
        return Verification(False, ["documento vacío"], [], {}, commands, 0)

    names = [command["name"] for command in commands]
    text, undecodable = decode_text(blob, codec=codec)
    identity = extract_identity(text)

    if "init" not in names:
        # python-escpos no emite ESC @ al construir el Dummy: el firmware
        # conserva su estado. Es una advertencia, no un documento inválido.
        warnings.append("el documento no incluye inicialización ESC @")
    if expectations.require_codepage and "codepage" not in names:
        warnings.append("el documento no declara codepage (ESC t)")
    if expectations.require_cut and "cut" not in names:
        errors.append("falta el comando de corte GS V")
    if undecodable:
        errors.append(f"{undecodable} caracteres no decodificables con {codec}")
    if "unknown_escape" in names:
        warnings.append("el documento contiene comandos ESC/POS no reconocidos")

    if expectations.order_ref:
        if identity["order_ref"] != expectations.order_ref:
            errors.append(
                f"pedido esperado {expectations.order_ref!r}, "
                f"encontrado {identity['order_ref']!r}")
    if expectations.department:
        if identity["department"] != expectations.department:
            errors.append(
                f"departamento esperado {expectations.department!r}, "
                f"encontrado {identity['department']!r}")
        else:
            # Aislamiento: una comanda de Cocina no debe nombrar otro departamento
            others = {"Cocina", "Pizzería"} - {expectations.department}
            for other in others:
                if re.search(rf"^{re.escape(other)}$", text, re.MULTILINE):
                    errors.append(f"documento de {expectations.department} "
                                  f"menciona {other}")
    if expectations.kind and identity["kind"] != expectations.kind:
        errors.append(f"tipo esperado {expectations.kind!r}, "
                      f"encontrado {identity['kind']!r}")
    if expectations.note:
        if not any(expectations.note in note for note in identity["notes"]):
            errors.append(f"falta la nota {expectations.note!r}")
    if expectations.total:
        if identity["total"] != expectations.total:
            errors.append(f"total esperado {expectations.total!r}, "
                          f"encontrado {identity['total']!r}")
    for qty, name in expectations.products:
        if not any(item["name"].lower().startswith(name.lower())
                   and item["qty"].startswith(qty)
                   for item in identity["products"]):
            errors.append(f"falta el producto {qty} x {name}")
    return Verification(not errors, errors, warnings, identity, commands,
                        undecodable)


# ------------------------------------------------------------------- servidor

@dataclass
class ReceivedDocument:
    sequence: int
    profile: str
    port: int
    received_at: str
    sha256: str
    bytes_len: int
    accepted_bytes: int
    fault: str
    truncated: bool
    bin_file: str
    text_file: str
    text_preview: str
    verification: Optional[dict] = None

    def describe(self) -> dict:
        return asdict(self)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:  # pragma: no cover - se ejercita por sockets
        lab: EscPosLab = self.server.lab  # type: ignore[attr-defined]
        lab._handle(self.request, self.client_address)


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    lab: "EscPosLab"


class EscPosLab:
    """Endpoint TCP ESC/POS independiente, con perfil y fallos controlados."""

    def __init__(self, profile: str, host: str = "127.0.0.1", port: int = 0,
                 save_dir: str | Path | None = None, fault: str = "none",
                 expected: Expectations | None = None, codec: str = "cp850",
                 slow_delay_s: float = 1.5, truncate_bytes: int = 24,
                 offline_status: int = 0x13):
        if profile not in PROFILE_DEFINITIONS:
            raise ValueError(f"perfil desconocido: {profile}")
        if fault not in FAULT_MODES:
            raise ValueError(f"fallo desconocido: {fault}")
        self.profile = PROFILE_DEFINITIONS[profile]
        self.key = self.profile["key"]
        self.codec = codec
        self.slow_delay_s = slow_delay_s
        self.truncate_bytes = truncate_bytes
        self.offline_status = offline_status
        self._lock = threading.Lock()
        self._documents: list[ReceivedDocument] = []
        self._sequence = 0
        self._fault = fault
        self._expected = expected
        self.save_dir = Path(save_dir) if save_dir else None
        if self.save_dir is not None:
            self.save_dir.mkdir(parents=True, exist_ok=True)
            (self.save_dir / "documents.jsonl").touch()
        self._server = _Server((host, port), _Handler)
        self._server.lab = self
        self.host, self.port = self._server.server_address[:2]
        self._thread = threading.Thread(
            target=self._server.serve_forever, name=f"lba-lab-{self.key}",
            daemon=True)
        self._thread.start()
        log.info("laboratorio %s escuchando en %s:%s (fallo=%s)",
                 self.key, self.host, self.port, self._fault)

    # --------------------------------------------------------------- control
    @property
    def fault(self) -> str:
        return self._fault

    def set_fault(self, fault: str) -> None:
        if fault not in FAULT_MODES:
            raise ValueError(f"fallo desconocido: {fault}")
        with self._lock:
            self._fault = fault
        log.info("laboratorio %s: fallo=%s", self.key, fault)

    def set_expectations(self, expected: Expectations | None) -> None:
        with self._lock:
            self._expected = expected

    def documents(self) -> list[ReceivedDocument]:
        with self._lock:
            return list(self._documents)

    def clear(self) -> None:
        with self._lock:
            self._documents.clear()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "EscPosLab":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------ recepción
    def _handle(self, conn: socket.socket, address) -> None:
        with self._lock:
            fault = self._fault
        if fault == "reject":
            _reset(conn)
            self._record_fault_attempt("reject", 0)
            return
        if fault == "slow":
            time.sleep(self.slow_delay_s)
        blob = bytearray()
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                blob.extend(chunk)
        except OSError:
            pass
        if fault == "offline":
            # Impresora no disponible: los bytes no se aceptaron.
            # No debe quedar documento (evidencia falsa positiva).
            try:
                conn.sendall(bytes((self.offline_status,)))
            except OSError:
                pass
            self._record_fault_attempt("offline", len(blob))
            return
        received = bytes(blob)
        if not received:
            return
        if fault == "truncate":
            kept = received[: self.truncate_bytes]
        elif fault == "corrupt":
            kept = bytearray(received)
            for index in range(0, len(kept), 7):
                kept[index] ^= 0xFF
            kept = bytes(kept)
        else:
            kept = received
        self._persist(received, kept, fault)
        if fault in ("truncate", "corrupt"):
            _reset(conn)

    def _record_fault_attempt(self, fault: str, size: int) -> None:
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        log.warning("laboratorio %s: intento rechazado (%s, %d bytes)",
                    self.key, fault, size)
        if self.save_dir is not None:
            with (self.save_dir / "faults.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "sequence": sequence, "profile": self.key, "fault": fault,
                    "bytes_received": size,
                    "received_at": datetime.now(timezone.utc).isoformat(
                        timespec="milliseconds"),
                }, sort_keys=True) + "\n")

    def _persist(self, received: bytes, kept: bytes, fault: str) -> None:
        digest = hashlib.sha256(kept).hexdigest()
        text, undecodable = decode_text(kept, codec=self.codec)
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
            expected = self._expected
        verification = verify_document(
            kept, expectations=expected, codec=self.codec).describe()
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        base = f"{self.key}-{sequence:04d}-{digest[:8]}"
        with self._lock:
            bin_file = txt_file = ""
            if self.save_dir is not None:
                bin_path = self.save_dir / f"{base}.escpos.bin"
                txt_path = self.save_dir / f"{base}.txt"
                bin_path.write_bytes(kept)
                txt_path.write_text(text, encoding="utf-8", errors="replace")
                bin_file, txt_file = bin_path.name, txt_path.name
            document = ReceivedDocument(
                sequence=sequence, profile=self.key, port=self.port,
                received_at=stamp, sha256=digest, bytes_len=len(kept),
                accepted_bytes=len(received),
                fault=fault, truncated=len(kept) != len(received),
                bin_file=bin_file, text_file=txt_file,
                text_preview=text[:2000], verification=verification)
            self._documents.append(document)
            if self.save_dir is not None:
                with (self.save_dir / "documents.jsonl").open(
                        "a", encoding="utf-8") as journal:
                    journal.write(json.dumps({
                        **document.describe(),
                        "undecodable_chars": undecodable,
                    }, sort_keys=True, ensure_ascii=False) + "\n")
        log.info("laboratorio %s: documento %s (%d bytes, verificado=%s)",
                 self.key, base, len(kept), verification["ok"])

    # -------------------------------------------------------------- informes
    def report(self, jobs: Iterable[dict] | None = None,
               duplicate_expected: bool = False) -> dict:
        """Informe con correlación opcional contra los trabajos del servidor.

        La correlación es por SHA-256 de ``bytes_hex`` (lo que el servidor dice
        haber transmitido) frente a lo recibido. Demuestra integridad de la
        transmisión, no impresión física.
        """
        documents = self.documents()
        by_hash: dict[str, list[int]] = {}
        for document in documents:
            by_hash.setdefault(document.sha256, []).append(document.sequence)
        duplicates = {sha: seq for sha, seq in by_hash.items() if len(seq) > 1}

        correlation: list[dict] = []
        if jobs is not None:
            index = {}
            for job in jobs:
                digest = job.get("bytes_sha256")
                if not digest:
                    payload = job.get("bytes_hex") or ""
                    if payload:
                        try:
                            digest = hashlib.sha256(
                                bytes.fromhex(payload)).hexdigest()
                        except ValueError:
                            continue
                if digest:
                    index[digest] = job
            for document in documents:
                job = index.get(document.sha256)
                correlation.append({
                    "sequence": document.sequence,
                    "profile": document.profile,
                    "sha256": document.sha256,
                    "job_id": job.get("id") if job else None,
                    "job_status": job.get("status") if job else None,
                    "job_printer_id": job.get("printer_id") if job else None,
                    "bytes_match": bool(job),
                })

        report = {
            "profile": self.key,
            "label": self.profile["label"],
            "host": self.host,
            "port": self.port,
            "fault": self.fault,
            "document_count": len(documents),
            "verified_count": sum(
                1 for d in documents
                if (d.verification or {}).get("ok")),
            "failed_verification": [
                {"sequence": d.sequence,
                 "errors": (d.verification or {}).get("errors", [])}
                for d in documents
                if not (d.verification or {}).get("ok")
            ],
            "duplicates": duplicates,
            "duplicate_expected": duplicate_expected,
            "documents": [d.describe() for d in documents],
            "correlation": correlation,
        }
        return report

    def write_reports(self, directory: str | Path, jobs: Iterable[dict] | None = None,
                      duplicate_expected: bool = False,
                      name: str | None = None) -> dict:
        """Escribe ``report-<perfil>.json`` y un HTML legible."""
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        data = self.report(jobs=jobs, duplicate_expected=duplicate_expected)
        slug = name or self.key
        (target / f"report-{slug}.json").write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        (target / f"report-{slug}.html").write_text(
            render_html_report([data]), encoding="utf-8")
        return data


def render_html_report(reports: list[dict]) -> str:
    """Informe HTML autocontenido (sin assets externos, sin secretos)."""
    rows: list[str] = []
    for report in reports:
        for document in report["documents"]:
            verification = document.get("verification") or {}
            state = "OK" if verification.get("ok") else "FALLO"
            errors = "; ".join(verification.get("errors") or []) or "—"
            rows.append(
                "<tr>"
                f"<td>{html.escape(str(report['profile']))}</td>"
                f"<td>{document['sequence']}</td>"
                f"<td>{document['bytes_len']}</td>"
                f"<td><code>{html.escape(document['sha256'][:16])}…</code></td>"
                f"<td>{state}</td>"
                f"<td>{html.escape(errors)}</td>"
                "</tr>")
    totals = "".join(
        f"<li><strong>{html.escape(str(r['profile']))}</strong>: "
        f"{r['document_count']} documentos, {r['verified_count']} verificados, "
        f"{len(r['duplicates'])} hashes duplicados</li>"
        for r in reports)
    return f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<title>LBA — informe del laboratorio ESC/POS</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem;color:#111}}
table{{border-collapse:collapse;width:100%}}
th,td{{border:1px solid #ccc;padding:.4rem .6rem;text-align:left;font-size:.9rem}}
th{{background:#f3f4f6}} code{{font-family:ui-monospace,monospace}}
.note{{background:#fff7ed;border-left:4px solid #f97316;padding:.8rem;margin:1rem 0}}
</style></head><body>
<h1>Laboratorio de impresoras virtuales ESC/POS</h1>
<div class="note">Este informe demuestra recepción y verificación de bytes en
endpoints virtuales. <strong>No demuestra impresión física</strong> ni certifica
un modelo de impresora concreto.</div>
<ul>{totals}</ul>
<table><thead><tr><th>Perfil</th><th>#</th><th>Bytes</th><th>SHA-256</th>
<th>Verificación</th><th>Errores</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
</body></html>
"""


def _reset(conn: socket.socket) -> None:
    """Cierra con RST para simular una impresora que corta la conexión."""
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                        b"\x01\x00\x00\x00\x00\x00\x00\x00")
    except OSError:
        pass
    try:
        conn.close()
    except OSError:
        pass


def start_lab(profile: str, **kwargs) -> EscPosLab:
    """Atajo para tests: laboratorio en un puerto efímero."""
    return EscPosLab(profile, **kwargs)


def main() -> None:  # pragma: no cover - CLI
    parser = argparse.ArgumentParser(
        description="Impresora virtual ESC/POS por departamento")
    parser.add_argument("--profile", required=True,
                        choices=sorted(PROFILE_DEFINITIONS))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--save-dir", default=None)
    parser.add_argument("--fault", default="none", choices=FAULT_MODES)
    parser.add_argument("--codec", default="cp850")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    lab = start_lab(args.profile, host=args.host, port=args.port,
                    save_dir=args.save_dir, fault=args.fault, codec=args.codec)
    print(json.dumps({"profile": lab.key, "host": lab.host, "port": lab.port,
                      "fault": lab.fault}), flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        lab.close()


if __name__ == "__main__":  # pragma: no cover
    main()
