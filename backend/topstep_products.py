"""Product labels from Topstep provider names, independent of trading permission."""
import re


def evaluation_or_xfa(provider_name):
    prefix = re.split(r"[-_\s]", (provider_name or "").strip().upper(), maxsplit=1)[0]
    if re.fullmatch(r"\d+KTC", prefix):
        return "Evaluation"
    if re.fullmatch(r"(?:\d+K)?(?:EXPRESS|XFA)", prefix):
        return "XFA"
    return None
