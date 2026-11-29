"""
Log Parser: Extracts isolated error stack traces, failing files, line numbers, and root errors.
"""

import re
from typing import Optional, List, Dict, Any
from pydantic import BaseModel

from patchwork.extractor.cleaner import clean_ci_log


class CrashLocation(BaseModel):
    file_path: str
    line_number: int
    is_test_file: bool = False
    context_line: Optional[str] = None


class ExtractedErrorContext(BaseModel):
    raw_stack_trace: str
    isolated_traceback: str
    error_type: str
    error_message: str
    failing_file: str
    failing_line: int
    test_file: Optional[str] = None
    test_name: Optional[str] = None
    stack_frames: List[CrashLocation] = []
    all_failed_tests: List[str] = []
    failed_test_files: List[str] = []
    additional_tracebacks: List[str] = []


# Python Traceback Pattern: File "foo.py", line 123, in func
PY_TRACEBACK_FRAME_REGEX = re.compile(
    r'File\s+["\'](?P<file>[^"\']+)["\'],\s+line\s+(?P<line>\d+)(?:,\s+in\s+(?P<func>[^\n]+))?(?:\n\s+(?P<code>[^\n]+))?'
)

# Pytest short location pattern: path/to/file.py:123: ErrorType
PYTEST_LOC_REGEX = re.compile(
    r'(?P<file>[a-zA-Z0-9_\-./\\]+\.py):(?P<line>\d+):\s+(?:in\s+\w+|\w+Error|AssertionError|Exception)'
)

# Generic Exception Line: ZeroDivisionError: division by zero
EXCEPTION_LINE_REGEX = re.compile(
    r'^(?:E\s+)?(?P<type>[A-Za-z0-9_.]*(?:Error|Exception|Failure|Panic|Fault)):\s*(?P<msg>.*)$',
    re.MULTILINE
)

# Pytest failure summary: FAILED tests/test_foo.py::test_bar - ZeroDivisionError: ...
PYTEST_FAILED_SUMMARY_REGEX = re.compile(
    r'FAILED\s+(?P<file>[^\s:]+)::(?P<test>[^\s\-]+)(?:\s+-\s+(?P<summary>.*))?'
)


def _is_test_path(path: str) -> bool:
    norm = path.replace("\\", "/").lower()
    return "test" in norm or "spec" in norm


def _is_third_party_or_std(path: str) -> bool:
    norm = path.replace("\\", "/").lower()
    return any(p in norm for p in ["site-packages", "dist-packages", "/lib/python", "anaconda", ".venv", "/usr/"])


def extract_stack_trace(raw_log: str) -> Optional[ExtractedErrorContext]:
    """
    Slices raw CI log to isolate the exact crash traceback,
    identifying the target application file and failing line.
    """
    cleaned = clean_ci_log(raw_log)

    # 1. Collect all summary failed tests
    summary_map = {}
    all_failed_tests: List[str] = []
    failed_test_files: List[str] = []
    for m in PYTEST_FAILED_SUMMARY_REGEX.finditer(cleaned):
        t_name = m.group("test")
        t_file = m.group("file")
        summary_map[t_name] = t_file
        all_failed_tests.append(f"{t_file}::{t_name}")
        all_failed_tests.append(t_name)
        if t_file not in failed_test_files:
            failed_test_files.append(t_file)

    # 2. Check for Pytest Failure Blocks (e.g. __________________ test_name ___________________)
    block_pattern = re.compile(r'_{3,}\s*([a-zA-Z0-9_\[\]\-\.:]+)\s*_{3,}\n(.*?)(?=\n_{3,}|\n={3,}|\Z)', re.DOTALL)
    blocks = block_pattern.findall(cleaned)

    if blocks:
        app_contexts: List[ExtractedErrorContext] = []
        candidate_contexts: List[ExtractedErrorContext] = []
        for test_id, block_text in blocks:
            test_id = test_id.strip()
            frames: List[CrashLocation] = []
            for match in PY_TRACEBACK_FRAME_REGEX.finditer(block_text):
                fpath = match.group("file")
                if _is_third_party_or_std(fpath):
                    continue
                frames.append(CrashLocation(
                    file_path=fpath,
                    line_number=int(match.group("line")),
                    is_test_file=_is_test_path(fpath),
                    context_line=match.group("code")
                ))
            if not frames:
                for match in PYTEST_LOC_REGEX.finditer(block_text):
                    fpath = match.group("file")
                    if _is_third_party_or_std(fpath):
                        continue
                    frames.append(CrashLocation(
                        file_path=fpath,
                        line_number=int(match.group("line")),
                        is_test_file=_is_test_path(fpath)
                    ))

            exc_matches = list(EXCEPTION_LINE_REGEX.finditer(block_text))
            err_type = exc_matches[-1].group("type") if exc_matches else "UnknownError"
            err_msg = exc_matches[-1].group("msg").strip() if exc_matches else "Failure detected in build output"

            test_file = summary_map.get(test_id)
            if not test_file:
                test_frames = [f for f in frames if f.is_test_file]
                if test_frames:
                    test_file = test_frames[0].file_path
            if test_file and test_file not in failed_test_files:
                failed_test_files.append(test_file)

            app_frames = [f for f in frames if not f.is_test_file]
            target_frame = app_frames[-1] if app_frames else (frames[-1] if frames else None)

            if target_frame:
                ctx = ExtractedErrorContext(
                    raw_stack_trace=block_text.strip(),
                    isolated_traceback=block_text.strip(),
                    error_type=err_type,
                    error_message=err_msg,
                    failing_file=target_frame.file_path,
                    failing_line=target_frame.line_number,
                    test_file=test_file,
                    test_name=test_id,
                    stack_frames=frames,
                    all_failed_tests=all_failed_tests,
                    failed_test_files=failed_test_files,
                )
                if app_frames:
                    app_contexts.append(ctx)
                else:
                    candidate_contexts.append(ctx)

        ordered_contexts = app_contexts + candidate_contexts
        if ordered_contexts:
            primary = ordered_contexts[0]
            seen_signatures = {(primary.error_type, primary.failing_file, primary.failing_line)}
            additional_blocks: List[str] = []
            for other in ordered_contexts[1:]:
                sig = (other.error_type, other.failing_file, other.failing_line)
                if sig in seen_signatures:
                    continue
                seen_signatures.add(sig)
                header = f"--- {other.test_file or 'test'}::{other.test_name or 'unknown'} ({other.error_type}) ---"
                additional_blocks.append(f"{header}\n{other.isolated_traceback}")

            if additional_blocks:
                primary.additional_tracebacks = additional_blocks
                extra_text = "\n\n".join(additional_blocks)[:3500]
                primary.isolated_traceback = (
                    f"{primary.isolated_traceback}\n\n"
                    f"=== Additional Distinct Failures in CI Run ===\n{extra_text}"
                )
            return primary

    # Fallback: global traceback section or generic exception search
    traceback_slice = ""
    tb_start = cleaned.find("Traceback (most recent call last):")
    if tb_start != -1:
        # Find end of traceback (first unindented line after frames or summary)
        tb_end = cleaned.find("\n\n", tb_start + 35)
        if tb_end == -1:
            tb_end = tb_start + 4000
        traceback_slice = cleaned[tb_start:tb_end].strip()
    elif "=== FAILURES ===" in cleaned or "=== FAILURES" in cleaned:
        fail_start = cleaned.find("=== FAILURES")
        fail_end = cleaned.find("=== short test summary", fail_start)
        if fail_end == -1:
            fail_end = cleaned.find("=== 1 failed", fail_start)
        if fail_end == -1:
            fail_end = fail_start + 5000
        traceback_slice = cleaned[fail_start:fail_end].strip()
    else:
        # Fallback: find any line containing 'Error:' or 'Exception:' and grab surrounding context
        exc_match = EXCEPTION_LINE_REGEX.search(cleaned)
        if exc_match:
            idx = exc_match.start()
            start_window = max(0, idx - 1500)
            end_window = min(len(cleaned), idx + 500)
            traceback_slice = cleaned[start_window:end_window].strip()
        else:
            # If no obvious exception, return None
            return None

    # Find error type and message
    error_type = "UnknownError"
    error_message = "Failure detected in build output"
    exc_matches = list(EXCEPTION_LINE_REGEX.finditer(traceback_slice))
    if exc_matches:
        last_exc = exc_matches[-1]
        error_type = last_exc.group("type")
        error_message = last_exc.group("msg").strip()

    # Extract all stack frames
    frames: List[CrashLocation] = []
    
    # Check File "...", line 123
    for match in PY_TRACEBACK_FRAME_REGEX.finditer(traceback_slice):
        fpath = match.group("file")
        if _is_third_party_or_std(fpath):
            continue
        line_num = int(match.group("line"))
        code_line = match.group("code")
        frames.append(CrashLocation(
            file_path=fpath,
            line_number=line_num,
            is_test_file=_is_test_path(fpath),
            context_line=code_line
        ))

    # Also check pytest location format (file.py:123:)
    if not frames:
        for match in PYTEST_LOC_REGEX.finditer(traceback_slice):
            fpath = match.group("file")
            if _is_third_party_or_std(fpath):
                continue
            line_num = int(match.group("line"))
            frames.append(CrashLocation(
                file_path=fpath,
                line_number=line_num,
                is_test_file=_is_test_path(fpath)
            ))

    if not frames:
        # If no frame matched inside slice, check whole log
        for match in PY_TRACEBACK_FRAME_REGEX.finditer(cleaned):
            fpath = match.group("file")
            if not _is_third_party_or_std(fpath):
                frames.append(CrashLocation(
                    file_path=fpath,
                    line_number=int(match.group("line")),
                    is_test_file=_is_test_path(fpath),
                    context_line=match.group("code")
                ))

    # Determine the source file that actually contains the bug:
    target_frame: Optional[CrashLocation] = None
    app_frames = [f for f in frames if not f.is_test_file]
    if app_frames:
        target_frame = app_frames[-1]
    elif frames:
        target_frame = frames[-1]
    else:
        return None

    first_summary = PYTEST_FAILED_SUMMARY_REGEX.search(cleaned)
    fallback_test_file = first_summary.group("file") if first_summary else None
    fallback_test_name = first_summary.group("test") if first_summary else None

    return ExtractedErrorContext(
        raw_stack_trace=traceback_slice,
        isolated_traceback=traceback_slice,
        error_type=error_type,
        error_message=error_message,
        failing_file=target_frame.file_path,
        failing_line=target_frame.line_number,
        test_file=fallback_test_file,
        test_name=fallback_test_name,
        stack_frames=frames,
        all_failed_tests=all_failed_tests,
        failed_test_files=failed_test_files,
    )
