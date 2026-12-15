from ._format import redact_secrets


def get_insights(result: object) -> str:
    from ._ask import _AI_DEFAULT_MODEL, _ask_zedda_ai, _build_ask_context

    question = "Provide a general analysis of this dataset. Highlight any potential data quality issues, interesting distributions, or strong correlations."
    context_json = _build_ask_context(result, question)
    answer, err_or_usage = _ask_zedda_ai(context_json, question, _AI_DEFAULT_MODEL)

    if answer is None:
        # SEC-P03: REDACT API KEYS & Bearer tokens from error messages
        error_msg = redact_secrets(str(err_or_usage))
        raise RuntimeError(error_msg)
    return str(answer)
