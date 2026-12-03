"""End-to-end checks for single-save finishing and transactional publishing."""

import concurrent.futures
import io
import statistics
import threading
import time

import pikepdf
from pypdf import PdfReader
from pypdf import PdfWriter
from reportlab.pdfgen import canvas

from tools.fx_edit_password import protect_pdf_editing
from tools.fx_watermark_finish import verify_pdf_output
import tools.fx_watermark_core as core


def parallel_pdf_verification_probe(path, password):
    """Force a concurrent open so verification races fail deterministically."""
    original_open = pikepdf.open
    active = 0
    active_lock = threading.Lock()

    def concurrent_open(*args, **kwargs):
        nonlocal active
        with active_lock:
            active += 1
            overlap = active > 1
        try:
            time.sleep(0.004)
            if overlap:
                raise pikepdf.PasswordError("simulated concurrent PDF password open")
            return original_open(*args, **kwargs)
        finally:
            with active_lock:
                active -= 1

    try:
        pikepdf.open = concurrent_open
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            jobs = [pool.submit(verify_pdf_output, path, password) for _ in range(18)]
            return [type(job.exception()).__name__ for job in jobs if job.exception() is not None]
    finally:
        pikepdf.open = original_open


def run_watermark_finish_tests(mod, app, root, record):
    folder = root / "watermark_finish"
    folder.mkdir()
    source = folder / "source.pdf"
    writer = canvas.Canvas(str(source))
    for page in range(16):
        for line in range(45):
            writer.drawString(40, 800 - line * 16, f"Page {page + 1} line {line + 1}: Sample source text for watermark finishing.")
        writer.showPage()
    writer.save()
    header_footer_source = folder / "header_footer_source.pdf"
    writer = canvas.Canvas(str(header_footer_source), pagesize=(612, 792))
    for index, page_size in enumerate(((612, 792), (792, 612), (595, 842))):
        writer.setPageSize(page_size)
        writer.drawString(48, page_size[1] / 2, f"BODY-{index + 1}")
        writer.showPage()
    writer.save()
    header_footer_output = folder / "header_footer_output.pdf"
    header_footer_settings = {
        "content": "MAIN-WATERMARK",
        "font_name": "Helvetica",
        "english_font_name": "Arial",
        "font_size": 32,
        "opacity": 0.2,
        "angle": 45,
        "color": "#333333",
        "adaptive_page_size": True,
    }
    header_footer_packet = mod.create_watermark_packet(
        "MAIN-WATERMARK", "Helvetica", 32, 0.2, 45, color="#333333", english_font_name="Arial"
    )
    header_footer_status = mod.add_watermark_to_pdf(
        str(header_footer_source),
        str(header_footer_output),
        header_footer_packet,
        page_range="first",
        check_text="MAIN-WATERMARK",
        force_mode=True,
        adaptive_page_size=True,
        watermark_spec=header_footer_settings,
        header_text="BATCH-HEADER",
        footer_text="BATCH-FOOTER",
    )
    page_text = [page.extract_text() or "" for page in PdfReader(str(header_footer_output)).pages]
    record(
        "watermark_pdf_header_footer_all_pages_independent_of_watermark_range",
        header_footer_status == "SUCCESS"
        and len(page_text) == 3
        and all("BATCH-HEADER" in text and "BATCH-FOOTER" in text for text in page_text)
        and all(("MAIN-WATERMARK" in text) == (index == 0) for index, text in enumerate(page_text)),
        {"status": header_footer_status, "page_text": page_text},
    )

    template = folder / "template.pdf"
    writer = canvas.Canvas(str(template))
    writer.drawString(40, 700, "INSERTED TEMPLATE")
    writer.save()
    password = "finish-test-password"
    settings = dict(mod._get_watermark_settings(app), force_mode=True, insert_page_enabled=True,
                    insert_page_path=str(template), insert_page_position="end",
                    edit_password_enabled=True, edit_password=password)
    settings = mod._prepare_watermark_insert_page_settings(settings)

    original_save, original_write = pikepdf.Pdf.save, PdfWriter.write
    counts = {"save": 0, "write": 0}
    def counted_save(*args, **kwargs):
        counts["save"] += 1
        return original_save(*args, **kwargs)
    def counted_write(*args, **kwargs):
        counts["write"] += 1
        return original_write(*args, **kwargs)

    for guard in (False, True):
        settings["copy_guard_enabled"] = guard
        counts.update(save=0, write=0)
        pikepdf.Pdf.save, PdfWriter.write = counted_save, counted_write
        output = folder / f"output_{guard}.pdf"
        try:
            status = mod._watermark_process_pdf(source, output, settings)
        finally:
            pikepdf.Pdf.save, PdfWriter.write = original_save, original_write
        with pikepdf.open(output) as doc:
            correct = len(doc.pages) == 17 and doc.is_encrypted and not doc.allow.modify_other
        record(f"watermark_pdf_single_save_insert_password_guard_{guard}",
               status == "SUCCESS" and correct and sum(counts.values()) == 1, dict(counts))

    verify_errors = parallel_pdf_verification_probe(folder / "output_False.pdf", password)
    record("watermark_parallel_pdf_password_verification_isolated",
           not verify_errors, {"failures": len(verify_errors), "sample": verify_errors[:3]})

    save_lock = threading.Lock()
    encrypted_saves = 0

    def reject_parallel_encrypted_save(pdf, *args, **kwargs):
        nonlocal encrypted_saves
        if kwargs.get("encryption") is None:
            return original_save(pdf, *args, **kwargs)
        with save_lock:
            encrypted_saves += 1
            overlap = encrypted_saves > 1
        try:
            time.sleep(0.015)
            if overlap:
                raise RuntimeError("simulated concurrent encrypted PDF save")
            return original_save(pdf, *args, **kwargs)
        finally:
            with save_lock:
                encrypted_saves -= 1

    def save_one(index):
        return core._add_watermark_and_copy_guard_to_pdf(
            source, folder / f"parallel_guard_{index}.pdf",
            io.BytesIO(mod._watermark_make_pdf_packet(settings).getvalue()),
            "first", "standard", f"probe-{index}", edit_password=password,
        )

    pikepdf.Pdf.save = reject_parallel_encrypted_save
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            save_statuses = list(pool.map(save_one, range(12)))
    finally:
        pikepdf.Pdf.save = original_save
    record("watermark_parallel_guard_password_save_isolated",
           all(status == "SUCCESS" for status in save_statuses),
           [status for status in save_statuses if status != "SUCCESS"][:2])

    original_fast = core._add_watermark_and_copy_guard_to_pdf
    core._add_watermark_and_copy_guard_to_pdf = lambda *args, **kwargs: "ERROR:simulate fast-path failure"
    fallback = folder / "fallback.pdf"
    try:
        status = mod._watermark_process_pdf(source, fallback, settings)
    finally:
        core._add_watermark_and_copy_guard_to_pdf = original_fast
    verify_pdf_output(fallback, password)
    with pikepdf.open(fallback) as doc:
        fallback_ok = len(doc.pages) == 17 and str(doc.docinfo.get("/FXInsertedWatermarkPage")) == "Fengxi Toolbox"
    record("watermark_finish_compatibility_fallback", status == "SUCCESS" and fallback_ok)

    existing = folder / "existing.pdf"
    original_content = source.read_bytes()
    existing.write_bytes(original_content)
    original_verify = mod.verify_pdf_output
    def reject_output(*args):
        raise ValueError("simulate verification failure after encryption")
    mod.verify_pdf_output = reject_output
    try:
        status = mod._watermark_process_pdf(source, existing, settings)
        missing = folder / "must_not_be_published.pdf"
        missing_status = mod._watermark_process_pdf(source, missing, settings)
    finally:
        mod.verify_pdf_output = original_verify
    record("watermark_finish_failure_preserves_existing_and_hides_partial_output",
           status.startswith("ERROR:") and missing_status.startswith("ERROR:")
           and existing.read_bytes() == original_content and not missing.exists()
           and not list(folder.glob("fx_wm_pending_*")))

    # Compare the previous three-save sequence with the integrated pipeline,
    # including output validation in both measurements.
    settings["copy_guard_enabled"] = True
    old_times, new_times = [], []
    for repeat in range(4):
        baseline = folder / f"baseline_{repeat}.pdf"
        begin = time.perf_counter()
        status = mod.add_watermark_to_pdf(
            source, baseline, mod._watermark_make_pdf_packet(settings),
            check_text=settings["text"], force_mode=True, copy_guard=True,
            copy_guard_strength=settings["copy_guard_strength"],
        )
        if status != "SUCCESS":
            raise AssertionError(status)
        mod._insert_watermark_page_into_pdf(baseline, settings)
        protect_pdf_editing(baseline, password)
        verify_pdf_output(baseline, password)
        old_times.append(time.perf_counter() - begin)
        begin = time.perf_counter()
        status = mod._watermark_process_pdf(source, folder / f"integrated_{repeat}.pdf", settings)
        new_times.append(time.perf_counter() - begin)
        if status != "SUCCESS":
            raise AssertionError(status)
    record("watermark_finish_benchmark_16_pages",
           True, {"previous_median_seconds": round(statistics.median(old_times), 4),
                  "integrated_median_seconds": round(statistics.median(new_times), 4),
                  "sample": "synthetic 16-page text PDF; watermark + guard + insert + password + verification"})
