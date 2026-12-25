"""
pii_filter.py

Detect and mask common PII before storing memories.
"""

import re


class PIIFilter:

    EMAIL = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"

    # A digit run that may contain spaces, dots, dashes or brackets. Whether it is a
    # phone number is decided by its digit count (see _is_phone), not by the regex.
    PHONE_CANDIDATE = r"(?<![\w+])\+?\(?\d[\d\s().-]{5,}\d(?![\w])"

    CREDIT_CARD = r"\b(?:\d[ -]*?){13,16}\b"

    AADHAR = r"\b\d{4}\s?\d{4}\s?\d{4}\b"

    PAN = r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"

    @staticmethod
    def _is_phone(candidate: str) -> bool:
        digits = re.sub(r"\D", "", candidate)
        if candidate.startswith("+") or digits.startswith("00"):
            # International form: +91 98765 43210, 0091-98765-43210, +1 (415) 555-0100.
            return 8 <= len(digits.lstrip("0")) <= 15
        # National forms: 98765 43210, (022) 2345-6789, 098765 43210.
        return len(digits) == 10 or (len(digits) == 11 and digits.startswith("0"))

    def _phones(self, text: str):
        return [m for m in re.finditer(self.PHONE_CANDIDATE, text) if self._is_phone(m.group().strip())]

    def contains_pii(self, text: str) -> bool:

        if self._phones(text):
            return True

        patterns = [
            self.EMAIL,
            self.CREDIT_CARD,
            self.AADHAR,
            self.PAN,
            r"(?i)\b(?:password|secret|api[_ -]?key|verification code|otp)\s*(?:is|:|=)\s*\S+",
        ]

        return any(
            re.search(pattern, text)
            for pattern in patterns
        )

    def mask(self, text: str) -> str:

        text = re.sub(self.EMAIL, "[EMAIL]", text)
        for match in reversed(self._phones(text)):
            end = match.end() - (len(match.group()) - len(match.group().rstrip()))
            text = text[:match.start()] + "[PHONE]" + text[end:]
        text = re.sub(self.CREDIT_CARD, "[CARD]", text)
        text = re.sub(self.AADHAR, "[AADHAR]", text)
        text = re.sub(self.PAN, "[PAN]", text)

        return text

    def process(self, text: str):

        return {
            "contains_pii": self.contains_pii(text),
            "content": self.mask(text),
        }
