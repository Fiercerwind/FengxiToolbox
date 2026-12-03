"""Integration checks for batch watermark editing passwords."""

import time
from pathlib import Path

import pikepdf
from reportlab.pdfgen import canvas


def _retry_powerpoint_com_action(operation, *, delays=(0, 0.15, 0.35, 0.75)):
    import pywintypes

    for attempt, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        try:
            return operation()
        except pywintypes.com_error:
            if attempt == len(delays) - 1:
                raise


def powerpoint_transient_cleanup_probe():
    import pywintypes

    retry = globals().get("_retry_powerpoint_com_action")
    if not callable(retry):
        return False, {"error": "PowerPoint COM retry helper missing"}
    calls = {"close": 0, "quit": 0, "persistent": 0}

    def transient_close():
        calls["close"] += 1
        if calls["close"] == 1:
            raise pywintypes.com_error(-2147352567, "Call was rejected", None, None)

    def transient_quit():
        calls["quit"] += 1
        if calls["quit"] == 1:
            raise pywintypes.com_error(-2147352567, "Call was rejected", None, None)

    def persistent_failure():
        calls["persistent"] += 1
        raise pywintypes.com_error(-2147352567, "Call was rejected", None, None)

    retry(transient_close, delays=(0, 0))
    retry(transient_quit, delays=(0, 0))
    try:
        retry(persistent_failure, delays=(0, 0))
        persistent_reported = False
    except pywintypes.com_error:
        persistent_reported = True
    return calls == {"close": 2, "quit": 2, "persistent": 2} and persistent_reported, calls


def run_edit_password_tests(mod, app, root, record):
    folder = root / "watermark_edit_password"
    folder.mkdir()
    password = "FX-edit-2026"
    retry_ok, retry_detail = powerpoint_transient_cleanup_probe()
    record("watermark_powerpoint_transient_com_cleanup_retry", retry_ok, retry_detail)

    def pdf(path):
        writer = canvas.Canvas(str(path))
        writer.drawString(72, 720, "EDIT PASSWORD SOURCE")
        writer.save()

    def protected(path):
        with pikepdf.open(path) as doc:
            can_view = len(doc.pages) == 1 and doc.is_encrypted
            restrictions = not any((doc.allow.modify_other, doc.allow.modify_annotation,
                                    doc.allow.modify_assembly, doc.allow.modify_form))
            user_access = doc.user_password_matched and not doc.owner_password_matched
        with pikepdf.open(path, password=password) as doc:
            owner_access = doc.owner_password_matched
        try:
            with pikepdf.open(path, password="wrong-password") as doc:
                wrong_not_owner = not doc.owner_password_matched
        except pikepdf.PasswordError:
            wrong_not_owner = True
        return can_view and restrictions and user_access and owner_access and wrong_not_owner

    saved = mod._capture_preset_settings(app, "watermark")
    old_parallel = app.enable_multithread.get()
    try:
        mod._safe_named_widget_set(app, "wm_text", "EDIT PASSWORD WATERMARK")
        for name, value in {
            "wm_edit_password_enabled_var": True, "wm_edit_password_var": password,
            "wm_delete_var": False, "wm_convert_pdf": False,
            "wm_insert_page_enabled_var": False, "wm_skip_hyphen_var": True,
            "wm_skip_name_position_var": "开头", "wm_skip_name_text_var": "SKIP",
            "wm_copy_skipped_var": True, "wm_skip_pdf_type_var": False,
            "wm_skip_word_type_var": True, "wm_skip_ppt_type_var": False,
            "wm_overwrite_var": "force", "wm_copy_guard_enabled_var": False,
            "wm_complex_mode_var": False,
        }.items():
            mod._safe_var_set(app, name, value)
        app.enable_multithread.set(True)
        for name in ("normal_a.pdf", "normal_b.pdf", "SKIP.pdf"):
            pdf(folder / name)
        (folder / "type_skip.docx").write_bytes(b"type skipped source unchanged")
        output = folder / mod.RESULT_FOLDER_NAME
        output.mkdir()
        pdf(output / "normal_a.pdf")  # Existing output must gain protection.
        app.run_process(str(folder), "watermark")
        result = mod._get_last_task_result(app)
        record("watermark_edit_password_parallel_and_existing_output",
               result.get("success_count") == 2 and result.get("failed_count") == 0
               and protected(output / "normal_a.pdf") and protected(output / "normal_b.pdf"),
               {"counts": (result.get("success_count"), result.get("failed_count")),
                "failures": [line for line in getattr(app, "_fx_last_task_logs", [])
                             if "失败:" in line]})
        record("watermark_edit_password_rule_and_type_skips_unchanged",
               result.get("skipped_count") == 2
               and (output / "SKIP.pdf").read_bytes() == (folder / "SKIP.pdf").read_bytes()
               and (output / "type_skip.docx").read_bytes() == (folder / "type_skip.docx").read_bytes())

        settings = mod._get_watermark_settings(app)
        template = folder / "insert.pdf"
        pdf(template)
        settings.update(insert_page_enabled=True, insert_page_path=str(template))
        settings = mod._prepare_watermark_insert_page_settings(settings)
        inserted = folder / "inserted_output.pdf"
        status = mod._watermark_process_pdf(folder / "normal_a.pdf", inserted, settings)
        with pikepdf.open(inserted) as doc:
            insert_ok = len(doc.pages) == 2 and doc.is_encrypted and not doc.allow.modify_other
        record("watermark_edit_password_after_insert_page", status == "SUCCESS" and insert_ok)

        app.enable_multithread.set(False)
        single = folder / "serial.pdf"
        pdf(single)
        app.run_process(str(single), "watermark")
        serial_result = mod._get_last_task_result(app)
        serial_pdf = next((Path(p) for p in serial_result.get("outputs", []) if str(p).endswith(".pdf")), None)
        record("watermark_edit_password_serial", serial_result.get("success_count") == 1
               and serial_pdf is not None and protected(serial_pdf))
        password = "FX-edit-changed"
        mod._safe_var_set(app, "wm_edit_password_var", password)
        app.run_process(str(single), "watermark")
        record("watermark_edit_password_changed_password_reprocesses",
               mod._get_last_task_result(app).get("success_count") == 1 and protected(serial_pdf))

        mod._safe_var_set(app, "wm_overwrite_var", "smart")
        smart = folder / "smart_skip.pdf"
        settings = mod._get_watermark_settings(app)
        settings["edit_password_enabled"] = False
        mod._watermark_process_pdf(folder / "normal_a.pdf", smart, settings)
        smart_dst = folder / "smart_skipped_output.pdf"
        settings["edit_password_enabled"] = True
        status = mod._watermark_process_pdf(smart, smart_dst, settings)
        record("watermark_edit_password_smart_skip_unchanged", status.startswith("SKIP:") and not smart_dst.exists())

        mod._safe_var_set(app, "wm_edit_password_var", "")
        blank = folder / "blank.pdf"
        pdf(blank)
        app.run_process(str(blank), "watermark")
        blank_result = mod._get_last_task_result(app)
        record("watermark_edit_password_empty_rejected", blank_result.get("status") == "failed"
               and blank_result.get("processed_count") == 0 and not blank_result.get("outputs"))
        mod._safe_var_set(app, "wm_edit_password_var", password)
        snapshot = mod._capture_preset_settings(app, "watermark")
        mod._safe_var_set(app, "wm_edit_password_var", "changed")
        mod._apply_preset_settings(app, {"category": "watermark", "settings": snapshot}, switch_task=False)
        record("watermark_edit_password_settings_restore",
               app.wm_edit_password_var.get() == password and app.wm_edit_password_enabled_var.get())
        row = app._fx_wm_edit_password_row
        siblings = row.master.pack_slaves()
        before = siblings[siblings.index(row) - 1]
        rule_row = before
        insert_row = next(child for child in siblings if getattr(child, "_fx_wm_insert_page_controls", False))
        record("watermark_edit_password_ui_position_and_plaintext",
               getattr(rule_row, "_fx_wm_filename_rule_controls", False)
               and row.winfo_rootx() == rule_row.winfo_rootx() == insert_row.winfo_rootx()
               and int(row.pack_info().get("padx", 0)) == int(rule_row.pack_info().get("padx", 0)) == int(insert_row.pack_info().get("padx", 0))
               and not app.wm_edit_password_entry.cget("show"))

        import pythoncom
        pythoncom.CoInitialize()
        word = None
        try:
            word = mod._create_hidden_word_app()
            doc = word.Documents.Add()
            doc.Content.Text = "Word edit password source"
            word_src = folder / "word_source.docx"
            doc.SaveAs2(str(word_src), FileFormat=16)
            doc.Close(False)
            settings = mod._get_watermark_settings(app)
            settings["force_mode"] = True
            settings.update(insert_page_enabled=True, insert_page_path=str(template))
            settings = mod._prepare_watermark_insert_page_settings(settings)
            import tools.fx_watermark_core as core
            original_open = core.open_word_document_safely
            word_counts = {"open": 0, "save": 0}
            class CountedDocument:
                def __init__(self, doc):
                    self.doc = doc
                def __getattr__(self, name):
                    attr = getattr(self.doc, name)
                    if name in {"Save", "SaveAs", "SaveAs2"}:
                        def save(*args, **kwargs):
                            word_counts["save"] += 1
                            return attr(*args, **kwargs)
                        return save
                    return attr
            def counted_open(*args, **kwargs):
                word_counts["open"] += 1
                return CountedDocument(original_open(*args, **kwargs))
            for suffix in (".docx", ".doc"):
                dst = folder / ("word_protected" + suffix)
                source = word_src
                if suffix == ".doc":
                    legacy = word.Documents.Open(str(word_src))
                    source = folder / "word_source.doc"
                    legacy.SaveAs2(str(source), FileFormat=0)
                    legacy.Close(False)
                core.open_word_document_safely = counted_open
                try:
                    status = mod._watermark_process_word(source, dst, settings, word)
                finally:
                    core.open_word_document_safely = original_open
                check = word.Documents.Open(str(dst), ReadOnly=False, AddToRecentFiles=False)
                try:
                    read_ok = "Word edit password source" in check.Content.Text
                    restricted = check.ProtectionType == 3
                    try:
                        check.Unprotect(Password="wrong-password")
                    except Exception:
                        pass
                    wrong_rejected = check.ProtectionType == 3
                    check.Unprotect(Password=password)
                    editable = check.ProtectionType == -1
                    check.Content.InsertAfter(" Edited after password.")
                    check.Save()
                    record("watermark_edit_password_word" + suffix,
                           status == "SUCCESS" and read_ok and restricted and wrong_rejected and editable)
                finally:
                    check.Close(False)
            record("watermark_word_single_open_save_with_insert_and_password",
                   word_counts == {"open": 2, "save": 2}, word_counts)

            # Exercise the real Word-to-PDF task path, including final encryption.
            mod._safe_var_set(app, "wm_skip_word_type_var", False)
            mod._safe_var_set(app, "wm_convert_pdf", True)
            app.run_process(str(word_src), "watermark")
            converted = mod._get_last_task_result(app)
            paths = [Path(p) for p in converted.get("outputs", []) if str(p).endswith(".pdf")]
            record("watermark_edit_password_word_converted_pdf",
                   converted.get("success_count") == 1 and bool(paths) and protected(paths[0]))
        finally:
            if word is not None:
                word.Quit()
            pythoncom.CoUninitialize()

        import win32com.client
        pythoncom.CoInitialize()
        ppt = None
        presentation = None
        ppt_success = False
        ppt_error = ""
        try:
            ppt = win32com.client.DispatchEx("PowerPoint.Application")
            presentation = ppt.Presentations.Add()
            presentation.Slides.Add(1, 11)
            ppt_source = folder / "slides.pptx"
            presentation.SaveAs(str(ppt_source))
            _retry_powerpoint_com_action(presentation.Close)
            presentation = None
            app.run_process(str(ppt_source), "watermark")
            ppt_result = mod._get_last_task_result(app)
            outputs = [Path(p) for p in ppt_result.get("outputs", []) if str(p).endswith(".pdf")]
            ppt_success = ppt_result.get("success_count") == 1 and bool(outputs) and protected(outputs[0])
        except Exception as exc:
            ppt_error = f"PowerPoint workflow: {type(exc).__name__}: {exc}"
        finally:
            if presentation is not None:
                try:
                    _retry_powerpoint_com_action(presentation.Close)
                except Exception as exc:
                    ppt_error += f"; Close: {type(exc).__name__}: {exc}"
            if ppt is not None:
                try:
                    _retry_powerpoint_com_action(ppt.Quit)
                except Exception as exc:
                    ppt_error += f"; Quit: {type(exc).__name__}: {exc}"
            pythoncom.CoUninitialize()
        record("watermark_edit_password_ppt_converted_pdf", ppt_success and not ppt_error, ppt_error)

        original_verify = mod.verify_pdf_output
        def fail_protection(*args):
            raise OSError("simulated protection failure")
        fail_source = folder / "fail.pdf"
        pdf(fail_source)
        fail_output = output / "fail.pdf"
        fail_output.write_bytes(b"previous valid result must not be overwritten")
        mod._safe_var_set(app, "wm_delete_var", True)
        mod._safe_var_set(app, "wm_overwrite_var", "force")
        mod.verify_pdf_output = fail_protection
        try:
            app.run_process(str(fail_source), "watermark")
            failed = mod._get_last_task_result(app)
            record("watermark_edit_password_failure_keeps_source",
                   failed.get("status") == "failed" and failed.get("success_count") == 0
                   and fail_source.exists()
                   and fail_output.read_bytes() == b"previous valid result must not be overwritten"
                   and (output / "fail_处理失败原件.pdf").read_bytes() == fail_source.read_bytes())
        finally:
            mod.verify_pdf_output = original_verify
    finally:
        mod._apply_preset_settings(app, {"category": "watermark", "settings": saved}, switch_task=False)
        app.enable_multithread.set(old_parallel)
