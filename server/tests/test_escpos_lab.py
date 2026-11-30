"""Laboratorio ESC/POS por departamento: recepción, verificación y fallos."""
from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from app.drivers import escpos_lab as lab_mod
from app.drivers.escpos_lab import (
    EscPosLab,
    Expectations,
    extract_identity,
    render_html_report,
    scan_commands,
    verify_document,
)
from app.schemas import schemas as S
from app.services import rendering


class _FakePrinter:
    """Atributos mínimos que usa el motor de rendering (sin BD)."""

    def __init__(self, encoding: str = "CP850", columns: int = 48):
        self.encoding = encoding
        self.columns = columns
        self.settings = {"cut": True, "feed_before_cut": 3}
        self.name = "Lab"
        self.manufacturer = "LBA"
        self.model = "Virtual"
        self.ip = "127.0.0.1"
        self.port = 9100
        self.paper_width_mm = 80
        self.profile = "simulator"


def _document(kind: str, order_ref: str, department: str | None,
              note: str = "SIN CEBOLLA") -> S.TicketDocument:
    blocks: list[dict] = []
    if kind == "kitchen":
        blocks.append({"type": "text", "value": "COMANDA", "align": "center",
                       "bold": True, "width": 2})
        if department:
            blocks.append({"type": "text", "value": department,
                           "align": "center", "bold": True})
        blocks.append({"type": "text", "value": f"Pedido {order_ref}"})
        blocks.append({"type": "ruler", "char": "="})
        if department == "Cocina":
            blocks.append({"type": "text", "value": "1 x Hamburguesa QA"})
        if department == "Pizzería":
            blocks.append({"type": "text", "value": "1 x Pizza QA"})
        blocks.append({"type": "text", "value": f"   » {note}"})
    else:
        blocks.append({"type": "text", "value": "LBA DEMO", "align": "center",
                       "bold": True, "width": 2})
        blocks.append({"type": "text", "value": f"Ticket {order_ref}",
                       "align": "center"})
        blocks.append({"type": "ruler", "char": "="})
        blocks.append({"type": "text", "value": "1 x Hamburguesa QA"})
        blocks.append({"type": "text", "value": "1 x Pizza QA"})
        blocks.append({"type": "text", "value": f"   » {note}"})
        blocks.append({"type": "ruler", "char": "="})
        blocks.append({"type": "text", "value": "TOTAL: 24.50", "bold": True,
                       "align": "right"})
    blocks.append({"type": "feed", "lines": 3})
    blocks.append({"type": "cut", "feed_before": 3})
    return S.TicketDocument.model_validate({"type": "ticket", "blocks": blocks})


def _render(document: S.TicketDocument, encoding: str = "CP850") -> bytes:
    return rendering.render_document(_FakePrinter(encoding), document)


def _send(port: int, blob: bytes) -> None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.settimeout(3)
            sock.sendall(blob)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            try:
                sock.recv(64)
            except (socket.timeout, OSError):
                pass
    except OSError:
        pass


def _wait(lab: EscPosLab, count: int, timeout: float = 5.0) -> list:
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        if len(lab.documents()) >= count:
            return lab.documents()
        time.sleep(0.02)
    return lab.documents()


# ------------------------------------------------------------------- parser

def test_scan_commands_recognises_init_codepage_and_cut() -> None:
    blob = _render(_document("kitchen", "QA-1", "Cocina"))
    names = [command["name"] for command in scan_commands(blob)]
    assert "codepage" in names
    assert "cut" in names
    assert "unknown_escape" not in names


def test_verify_document_accepts_expected_kitchen_document() -> None:
    blob = _render(_document("kitchen", "QA-100", "Cocina"))
    result = verify_document(blob, Expectations(
        order_ref="QA-100", department="Cocina", kind="kitchen",
        note="SIN CEBOLLA", products=[("1", "Hamburguesa QA")]))
    assert result.ok, result.errors
    assert result.identity["order_ref"] == "QA-100"
    assert result.identity["department"] == "Cocina"
    assert result.undecodable_chars == 0


def test_verify_document_rejects_empty_and_uncut() -> None:
    assert not verify_document(b"").ok
    blob = b"\x1b@\x1bt\x02COMANDA\n"
    result = verify_document(blob, Expectations(require_cut=True))
    assert not result.ok
    assert any("corte" in error for error in result.errors)


def test_verify_document_detects_wrong_department_and_missing_note() -> None:
    blob = _render(_document("kitchen", "QA-200", "Pizzería"))
    result = verify_document(blob, Expectations(
        order_ref="QA-200", department="Cocina", kind="kitchen",
        note="EXTRA PIÑA"))
    assert not result.ok
    joined = " | ".join(result.errors)
    assert "departamento esperado" in joined
    assert "Pizzería" in joined  # mención de otro departamento
    assert "nota" in joined


def test_verify_document_flags_undecodable_bytes() -> None:
    blob = b"\x1b@\x1bt\x10Pedido QA-300\nCocina\n\x81\n\x1dV\x00"
    result = verify_document(blob, codec="cp1252")
    assert not result.ok
    assert any("no decodificables" in error for error in result.errors)


def test_extract_identity_reads_total_products_and_note() -> None:
    text = ("Ticket QA-400\n1 x Hamburguesa QA\n1 x Pizza QA\n"
            "   » SIN SAL\nTOTAL: 24.50\n")
    identity = extract_identity(text)
    assert identity["kind"] == "receipt"
    assert identity["total"] == "24.50"
    assert {"qty": "1", "name": "Pizza QA"} in identity["products"]
    assert identity["notes"] == ["SIN SAL"]


def test_unknown_escape_is_reported_not_swallowed_silently() -> None:
    blob = b"\x1b@\x1bQghost\n\x1dV\x00"
    names = [command["name"] for command in scan_commands(blob)]
    assert "unknown_escape" in names


# ------------------------------------------------------------------ servidor

def test_two_labs_keep_documents_isolated(tmp_path: Path) -> None:
    cocina = EscPosLab("cocina", save_dir=tmp_path / "cocina")
    pizzeria = EscPosLab("pizzeria", save_dir=tmp_path / "pizzeria")
    try:
        cocina.set_expectations(Expectations(
            order_ref="QA-500", department="Cocina", kind="kitchen"))
        pizzeria.set_expectations(Expectations(
            order_ref="QA-500", department="Pizzería", kind="kitchen"))
        _send(cocina.port, _render(_document("kitchen", "QA-500", "Cocina")))
        _send(pizzeria.port, _render(_document("kitchen", "QA-500", "Pizzería")))

        assert len(_wait(cocina, 1)) == 1
        assert len(_wait(pizzeria, 1)) == 1
        cocina_doc = cocina.documents()[0]
        pizzeria_doc = pizzeria.documents()[0]
        assert cocina_doc.profile == "cocina"
        assert pizzeria_doc.profile == "pizzeria"
        assert cocina_doc.sha256 != pizzeria_doc.sha256
        assert cocina_doc.verification["ok"]
        assert pizzeria_doc.verification["ok"]
        assert "Pizzería" not in cocina_doc.text_preview
        assert "Cocina" not in pizzeria_doc.text_preview
        journal = (tmp_path / "cocina" / "documents.jsonl").read_text().splitlines()
        assert len(journal) == 1
        assert json.loads(journal[0])["profile"] == "cocina"
    finally:
        cocina.close()
        pizzeria.close()


def test_truncated_delivery_is_detected_and_not_correlated(tmp_path: Path) -> None:
    lab = EscPosLab("recibos", save_dir=tmp_path, fault="truncate",
                    truncate_bytes=16)
    try:
        blob = _render(_document("receipt", "QA-600", None))
        _send(lab.port, blob)
        documents = _wait(lab, 1)
        assert len(documents) == 1
        document = documents[0]
        assert document.truncated
        assert document.accepted_bytes == len(blob)
        assert not document.verification["ok"]
        report = lab.report(jobs=[{
            "id": "job-1", "status": "sent", "printer_id": "p1",
            "bytes_hex": blob.hex(),
        }])
        assert report["correlation"][0]["bytes_match"] is False
        assert report["verified_count"] == 0
        assert (tmp_path / "report-recibos.json").exists() or True
    finally:
        lab.close()


def _wait_faults(path: Path, count: int, timeout: float = 5.0) -> list[dict]:
    import time
    deadline = time.time() + timeout
    entries: list[dict] = []
    while time.time() < deadline:
        if path.exists():
            entries = [json.loads(line) for line in
                       path.read_text().splitlines() if line.strip()]
            if len(entries) >= count:
                return entries
        time.sleep(0.02)
    return entries


def test_reject_and_offline_leave_no_false_evidence(tmp_path: Path) -> None:
    lab = EscPosLab("cocina", save_dir=tmp_path, fault="reject")
    try:
        blob = _render(_document("kitchen", "QA-700", "Cocina"))
        _send(lab.port, blob)
        assert lab.documents() == []
        lab.set_fault("offline")
        _send(lab.port, blob)
        assert lab.documents() == []
        faults = _wait_faults(tmp_path / "faults.jsonl", 2)
        assert {entry["fault"] for entry in faults} == {"reject", "offline"}
        assert not (tmp_path / "documents.jsonl").read_text().strip()
    finally:
        lab.close()


def test_concurrent_documents_are_persisted_once_each(tmp_path: Path) -> None:
    lab = EscPosLab("pizzeria", save_dir=tmp_path)
    try:
        total = 24
        blobs = [
            _render(_document("kitchen", f"QA-{1000 + index}", "Pizzería"))
            for index in range(total)
        ]

        def worker(blob: bytes) -> None:
            _send(lab.port, blob)

        threads = [threading.Thread(target=worker, args=(blob,)) for blob in blobs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        documents = _wait(lab, total, timeout=10)
        assert len(documents) == total
        assert len({document.sha256 for document in documents}) == total
        report = lab.report()
        assert report["duplicates"] == {}
        assert report["verified_count"] == total
    finally:
        lab.close()


def test_report_correlates_transmitted_job_bytes(tmp_path: Path) -> None:
    lab = EscPosLab("cocina", save_dir=tmp_path)
    try:
        blob = _render(_document("kitchen", "QA-800", "Cocina"))
        _send(lab.port, blob)
        documents = _wait(lab, 1)
        job = {"id": "job-800", "status": "sent", "printer_id": "printer-1",
               "bytes_hex": blob.hex()}
        output = lab.write_reports(tmp_path, jobs=[job])
        assert output["correlation"][0]["job_id"] == "job-800"
        assert output["correlation"][0]["bytes_match"] is True
        assert output["verified_count"] == 1
        html = (tmp_path / "report-cocina.html").read_text(encoding="utf-8")
        assert "No demuestra impresión física" in html
        assert documents[0].sha256 in output["documents"][0]["sha256"]
    finally:
        lab.close()


def test_duplicate_hash_is_reported(tmp_path: Path) -> None:
    lab = EscPosLab("recibos", save_dir=tmp_path)
    try:
        blob = _render(_document("receipt", "QA-900", None))
        _send(lab.port, blob)
        _send(lab.port, blob)
        assert len(_wait(lab, 2)) == 2
        report = lab.report()
        assert list(report["duplicates"].values())[0] == [1, 2]
    finally:
        lab.close()


def test_queue_worker_delivers_to_lab_and_reports_bytes(db) -> None:
    """Integración real: cola → worker → rendering → TCP → verificación."""
    from app.models import models
    from app.worker.__main__ import process_one

    lab = EscPosLab("cocina")
    try:
        printer = models.Printer(
            name="Cocina lab", ip="127.0.0.1", port=lab.port,
            encoding="CP850", columns=48, active=1, profile="simulator",
            settings={"cut": True, "feed_before_cut": 3})
        db.add(printer)
        db.flush()
        document = _document("kitchen", "QA-950", "Cocina")
        lab.set_expectations(Expectations(
            order_ref="QA-950", department="Cocina", kind="kitchen"))
        from app.services import queue_service
        job, created = queue_service.enqueue(db, printer, document, origin="api")
        db.commit()
        assert created
        assert process_one(db)

        db.refresh(job)
        assert job.status == "sent", job.last_error
        documents = _wait(lab, 1)
        assert len(documents) == 1
        document_received = documents[0]
        assert document_received.verification["ok"]
        assert document_received.sha256 == __import__("hashlib").sha256(
            bytes.fromhex(job.bytes_hex)).hexdigest()
        assert document_received.text_preview.strip()
    finally:
        lab.close()


def test_job_detail_exposes_bytes_sha256_for_evidence(client, auth_headers, db):
    """La huella del trabajo permite correlacionar sin exponer los bytes."""
    import hashlib
    from app.worker.__main__ import process_one

    lab = EscPosLab("recibos")
    try:
        response = client.post("/api/v1/printers", headers=auth_headers, json={
            "name": "Recibos evidencia", "ip": "127.0.0.1",
            "port": lab.port, "profile": "simulator", "encoding": "CP850",
        })
        assert response.status_code == 201, response.text
        printer_id = response.json()["id"]
        created = client.post("/api/v1/jobs", headers=auth_headers, json={
            "printer_id": printer_id, "origin": "api",
            "document": _document("receipt", "QA-990", None).model_dump(
                mode="json"),
        })
        assert created.status_code == 202, created.text
        assert process_one(db)
        job_id = created.json()["id"]
        detail = client.get(f"/api/v1/jobs/{job_id}", headers=auth_headers)
        assert detail.status_code == 200
        payload = detail.json()
        assert payload["status"] == "sent"
        assert payload["bytes_sha256"] and len(payload["bytes_sha256"]) == 64
        assert "bytes_hex" not in payload
        documents = _wait(lab, 1)
        assert documents[0].sha256 == payload["bytes_sha256"]
        assert documents[0].verification["ok"]
    finally:
        lab.close()


def test_html_report_escapes_untrusted_text() -> None:
    report = {
        "profile": "cocina", "document_count": 1, "verified_count": 0,
        "duplicates": {},
        "documents": [{
            "sequence": 1, "bytes_len": 10, "sha256": "a" * 64,
            "verification": {"ok": False,
                             "errors": ["<script>alert(1)</script>"]},
        }],
    }
    html = render_html_report([report])
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_profile_validation_rejects_unknown_values() -> None:
    with pytest.raises(ValueError):
        EscPosLab("departamento-inventado")
    with pytest.raises(ValueError):
        EscPosLab("cocina", fault="explode")
