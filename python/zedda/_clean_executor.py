"""
zedda._clean_executor — transactional execution engine for dataset cleaning.

Phase 7.2: Implements the Plan -> Approval -> Transactional Execute model (Section 4.4).
Steps:
1. write_temp_output
2. post_write_validate
3. fsync
4. write_versioned_backup
5. atomic_replace
6. write_rollback_manifest

Rollback guarantees: If any step fails before atomic replace, temp artifacts
are cleaned up and the original file is left untouched.
"""

from __future__ import annotations

import json
import hashlib
import os
import sys
import tempfile
import uuid
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import time
from typing import Any

from ._constants import (
    HIGH_CARDINALITY_UNIQUE_APPROX,
    ID_UNIQUE_PCT,
    NULL_IMPUTE_PCT,
    STR_ID_UNIQUE_PCT,
    is_int_type,
    is_numeric_type,
    is_text_or_unknown_type,
)
from ._errors import ZeddaError
from ._models import (
    CleanExecution,
    CleanExecutionStatus,
    CleaningPlan,
)


def apply_cleaning_fixes(
    df: Any,
    plan_or_profile: Any,
    original_cols: int | None = None,
) -> Any:
    """Canonical engine for applying cleaning fixes to a DataFrame.

    Supports both:
    1. CleaningPlan objects: apply_cleaning_fixes(df, plan) -> df
    2. DatasetProfile objects: apply_cleaning_fixes(df, profile, original_cols) -> (df, actions, dropped)
    """
    import pandas as pd

    if isinstance(plan_or_profile, CleaningPlan):
        cleaned = df.copy()
        for change in plan_or_profile.proposed_changes:
            col_name = change.column
            if col_name not in cleaned.columns:
                continue

            if change.operation == "drop":
                cleaned = cleaned.drop(columns=[col_name], errors="ignore")
            elif change.operation == "drop_invalid":
                if not pd.api.types.is_numeric_dtype(cleaned[col_name]):
                    coerced = pd.to_numeric(cleaned[col_name], errors="coerce")
                    if coerced.notna().any():
                        cleaned[col_name] = coerced
            elif change.operation == "impute":
                col_data = cleaned[col_name]
                if pd.api.types.is_numeric_dtype(
                    col_data
                ) and not pd.api.types.is_bool_dtype(col_data):
                    fill_val = col_data.median()
                else:
                    m = col_data.mode()
                    fill_val = m[0] if not m.empty else "Unknown"
                if pd.notna(fill_val):
                    if (
                        pd.api.types.is_integer_dtype(col_data)
                        and isinstance(fill_val, float)
                        and not float(fill_val).is_integer()
                    ):
                        col_data = col_data.astype(float)
                    cleaned[col_name] = col_data.fillna(fill_val).infer_objects()
            elif change.operation == "encode":
                cleaned[col_name] = pd.Categorical(cleaned[col_name]).codes
            elif change.operation == "clip":
                col_data = pd.to_numeric(cleaned[col_name], errors="coerce")
                upper = col_data.quantile(0.99)
                # FIX BUG-19: Only clip upper (the plan says p99 upper clip).
                if pd.notna(upper):
                    cleaned[col_name] = col_data.clip(upper=upper)

        return cleaned

    p = plan_or_profile
    audit_actions: list[dict[str, Any]] = []
    dropped_cols: list[str] = []

    for col in p.columns:
        col_name = col.name
        if col_name not in df.columns:
            continue

        col_data = df[col_name]
        null_count = int(col_data.isnull().sum())

        # High nulls -> drop (all column types, matching collect_warnings/clean)
        if col.null_pct > 50:
            df = df.drop(columns=[col_name], errors="ignore")
            dropped_cols.append(col_name)
            audit_actions.append(
                {
                    "column": col_name,
                    "action": "drop",
                    "reason": f"{col.null_pct:.1f}% nulls — too sparse",
                }
            )
            continue

        # Moderate nulls -> impute
        if null_count > 0 and col.null_pct > NULL_IMPUTE_PCT:
            if is_numeric_type(col.type_str):
                coerced = pd.to_numeric(col_data, errors="coerce")
                coerced_count = max(0, int(coerced.isnull().sum() - null_count))
                fill_val = coerced.median()
                if pd.notna(fill_val):
                    if (
                        pd.api.types.is_integer_dtype(coerced)
                        and isinstance(fill_val, float)
                        and not float(fill_val).is_integer()
                    ):
                        coerced = coerced.astype(float)
                    df[col_name] = coerced.fillna(fill_val).infer_objects()
                    audit_actions.append(
                        {
                            "column": col_name,
                            "action": "impute",
                            "fill_value": str(fill_val),
                            "cells_fixed": null_count + coerced_count,
                        }
                    )
            else:
                m = col_data.mode()
                fill_val = m[0] if not m.empty else "Unknown"
                df[col_name] = col_data.fillna(fill_val).infer_objects()
                audit_actions.append(
                    {
                        "column": col_name,
                        "action": "impute",
                        "fill_value": str(fill_val),
                        "cells_fixed": null_count,
                    }
                )

        from ._warnings import is_outlier_column

        # ID-like integer -> drop (exclude outlier columns matching warnings)
        if (
            is_int_type(col.type_str)
            and col.unique_pct > ID_UNIQUE_PCT
            and getattr(col, "total_count", 0) > 10
            and not is_outlier_column(col)
        ):
            df = df.drop(columns=[col_name], errors="ignore")
            dropped_cols.append(col_name)
            audit_actions.append(
                {
                    "column": col_name,
                    "action": "drop",
                    "reason": "ID-like column (unique_pct > 95%)",
                }
            )
            continue

        # ID-like string -> drop (matches collect_warnings/clean)
        if is_text_or_unknown_type(col.type_str) and col.unique_pct > STR_ID_UNIQUE_PCT:
            df = df.drop(columns=[col_name], errors="ignore")
            dropped_cols.append(col_name)
            audit_actions.append(
                {
                    "column": col_name,
                    "action": "drop",
                    "reason": "ID-like string column (unique_pct > 80%)",
                }
            )
            continue

        # High cardinality string -> label encode
        if (
            is_text_or_unknown_type(col.type_str)
            and col.unique_approx is not None
            and col.unique_approx > HIGH_CARDINALITY_UNIQUE_APPROX
        ):
            df[col_name] = pd.Categorical(df[col_name]).codes
            audit_actions.append(
                {
                    "column": col_name,
                    "action": "encode",
                    "reason": f"{col.unique_approx} unique values — label encoded",
                }
            )
            continue

        # Constant -> drop
        if col.is_constant:
            df = df.drop(columns=[col_name], errors="ignore")
            dropped_cols.append(col_name)
            audit_actions.append(
                {
                    "column": col_name,
                    "action": "drop",
                    "reason": "constant value",
                }
            )
            continue

        # Outlier -> clip
        from ._warnings import is_outlier_column

        if is_outlier_column(col):
            numeric_col = pd.to_numeric(df[col_name], errors="coerce").astype(float)
            upper = numeric_col.quantile(0.99)
            if pd.notna(upper):
                clipped = int((numeric_col > upper).sum())
                df[col_name] = numeric_col.clip(upper=upper)
                audit_actions.append(
                    {
                        "column": col_name,
                        "action": "clip",
                        "upper_bound": float(upper),
                        "cells_clipped": clipped,
                    }
                )

    return df, audit_actions, dropped_cols


__all__ = [
    "apply_cleaning_fixes",
    "_apply_cleaning_plan",
    "execute_cleaning_transaction",
]

_apply_cleaning_plan = apply_cleaning_fixes


@contextmanager
def _target_lock(target: Path):
    """Serialize transactions for one target across threads and processes."""
    lock_name = hashlib.sha256(str(target).encode("utf-8")).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / f"zedda-clean-{lock_name}.lock"
    with open(lock_path, "a+b") as lock_file:
        if sys.platform == "win32":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ZeddaError(
                    f"Another cleaning transaction is active for '{target}'"
                ) from exc
        else:
            import fcntl

            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ZeddaError(
                    f"Another cleaning transaction is active for '{target}'"
                ) from exc
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _with_target_lock(function):
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any):
        target_path = kwargs.get("target_path")
        if target_path is None and len(args) >= 3:
            target_path = args[2]
        if target_path is None:
            return function(*args, **kwargs)
        with _target_lock(Path(target_path).resolve()):
            return function(*args, **kwargs)

    return wrapped


@_with_target_lock
def execute_cleaning_transaction(
    df: Any,
    plan: CleaningPlan,
    target_path: str | Path | None,
    audit_actions: list[dict[str, Any]],
    score_before: int,
    score_after: int,
    version: str = "0.4.9.1",
    approved_by: str = "user",
) -> tuple[CleanExecution, str | None, str | None, str | None]:
    """Execute a dataset cleaning plan transactionally.

    Returns:
        tuple of (execution_record, final_output_path, backup_path, manifest_path)
    """
    if target_path is None:
        # In-memory DataFrame operation with no file target
        exec_record = CleanExecution(
            plan_id=plan.generated_from,
            approved_by=approved_by,
            status=CleanExecutionStatus.COMPLETE,
        )
        return exec_record, None, None, None

    target = Path(target_path).resolve()
    target_parent = target.parent
    if not target_parent.exists():
        raise ZeddaError(f"Target directory does not exist: '{target_parent}'")

    ext = target.suffix.lower()
    timestamp = int(time.time())
    transaction_id = uuid.uuid4().hex
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".tmp_clean_{transaction_id}_",
        suffix=target.suffix,
        dir=target_parent,
    )
    os.close(temp_fd)
    temp_file = Path(temp_name)
    versioned_backup = target_parent / f"{target.name}.backup_{transaction_id}"
    legacy_backup = target_parent / f"{target.name}.zedda-backup"
    manifest_file = target_parent / f"{target.name}.rollback.json"
    target_existed_before = target.exists()
    manifest_existed_before = manifest_file.exists()
    previous_manifest = manifest_file.read_bytes() if manifest_existed_before else None
    legacy_backup_existed_before = legacy_backup.exists()

    steps_taken: list[str] = []
    backup_created: str | None = None

    try:
        # Step 1: write_temp_output
        # Support all canonical data formats (.csv, .txt, .tsv, .parquet, .pq, .arrow, .ipc, .feather).
        from ._resolve import save_dataframe

        save_dataframe(df, temp_file, ext_override=ext, atomic=False)
        steps_taken.append("write_temp_output")

        # Step 2: post_write_validate
        if not temp_file.exists() or temp_file.stat().st_size == 0:
            raise ZeddaError(
                "Cleaned temp file validation failed: file is empty or missing"
            )
        steps_taken.append("post_write_validate")

        # Step 3: fsync
        try:
            with open(temp_file, "r+b") as f:
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            pass
        steps_taken.append("fsync")

        # Step 4: write_versioned_backup (if target file exists)
        if target_existed_before:
            import shutil

            # Versioned timestamp backup
            shutil.copy2(str(target), str(versioned_backup))
            # Legacy pointer backup (if not already present)
            if not legacy_backup.exists():
                shutil.copy2(str(target), str(legacy_backup))
            backup_created = str(versioned_backup)
            steps_taken.append("write_versioned_backup")

        # Step 5: atomic_replace
        os.replace(str(temp_file), str(target))
        steps_taken.append("atomic_replace")

        # Step 6: write_rollback_manifest
        from ._format import sha256_file

        post_clean_hash = sha256_file(target)

        manifest_data = {
            "plan_id": plan.generated_from,
            "target_file": target.name,
            "timestamp": timestamp,
            "transaction_id": transaction_id,
            "zedda_version": version,
            "score_before": score_before,
            "score_after": score_after,
            "backup_file": Path(backup_created).name if backup_created else None,
            "legacy_backup": legacy_backup.name if legacy_backup.exists() else None,
            "post_clean_hash": post_clean_hash,
            "actions": audit_actions,
            "status": "COMPLETE",
        }
        with open(manifest_file, "w", encoding="utf-8") as mf:
            json.dump(manifest_data, mf, indent=2, ensure_ascii=False)
        steps_taken.append("write_rollback_manifest")

        exec_record = CleanExecution(
            plan_id=plan.generated_from,
            approved_by=approved_by,
            steps=steps_taken,
            status=CleanExecutionStatus.COMPLETE,
        )
        return exec_record, str(target), backup_created, str(manifest_file)

    except Exception as e:
        # Transaction rollback on failure
        rollback_errors: list[str] = []
        manifest_restored = True
        if temp_file.exists():
            try:
                temp_file.unlink()
            except Exception as cleanup_err:
                rollback_errors.append(f"temporary-file cleanup failed: {cleanup_err}")

        # Restore or remove the manifest if a failure occurred after it was
        # opened. A partially written manifest is not a valid recovery record.
        try:
            if manifest_existed_before and previous_manifest is not None:
                manifest_file.write_bytes(previous_manifest)
            elif not manifest_existed_before and manifest_file.exists():
                manifest_file.unlink()
        except Exception as manifest_err:
            manifest_restored = False
            rollback_errors.append(
                f"rollback manifest restoration failed: {manifest_err}"
            )

        status = CleanExecutionStatus.FAILED
        rollback_msg = "Transaction failed before file modification."

        if (
            "write_versioned_backup" in steps_taken
            and backup_created
            and Path(backup_created).exists()
        ):
            import shutil

            try:
                shutil.copy2(backup_created, str(target))
                status = CleanExecutionStatus.ROLLED_BACK
                rollback_msg = (
                    "Transaction failed. Successfully rolled back from backup."
                )
            except Exception as rollback_err:
                status = CleanExecutionStatus.FAILED
                rollback_msg = (
                    f"CRITICAL: Transaction failed AND rollback failed: {rollback_err}"
                )
        elif (
            "atomic_replace" in steps_taken
            and not target_existed_before
            and target.exists()
        ):
            try:
                target.unlink()
                status = CleanExecutionStatus.ROLLED_BACK
                rollback_msg = "Transaction failed. Removed the newly created target during rollback."
            except Exception as rollback_err:
                status = CleanExecutionStatus.FAILED
                rollback_msg = (
                    "CRITICAL: Transaction failed AND new-target rollback failed: "
                    f"{rollback_err}"
                )

        # Remove artifacts created by this transaction only after the target
        # itself is known to be restored. Preserve them when recovery failed.
        target_restored = manifest_restored and (
            status == CleanExecutionStatus.ROLLED_BACK
            or "atomic_replace" not in steps_taken
        )
        if target_restored:
            for artifact in (versioned_backup,):
                if artifact.exists():
                    try:
                        artifact.unlink()
                    except Exception as cleanup_err:
                        rollback_errors.append(
                            f"backup cleanup failed for '{artifact}': {cleanup_err}"
                        )
            if not legacy_backup_existed_before and legacy_backup.exists():
                try:
                    legacy_backup.unlink()
                except Exception as cleanup_err:
                    rollback_errors.append(
                        f"backup cleanup failed for '{legacy_backup}': {cleanup_err}"
                    )

        if rollback_errors:
            status = CleanExecutionStatus.FAILED
            rollback_msg = (
                f"{rollback_msg} Rollback errors: {'; '.join(rollback_errors)}"
            )

        exec_record = CleanExecution(
            plan_id=plan.generated_from,
            approved_by=approved_by,
            steps=steps_taken,
            status=status,
        )
        raise ZeddaError(f"{rollback_msg} Original error: {e}") from e
