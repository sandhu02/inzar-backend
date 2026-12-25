from typing import Literal

EMAIL_CODE_DIGITS = 6
EMAIL_CODE_PATTERN = rf"^\d{{{EMAIL_CODE_DIGITS}}}$"

EmailCodePurpose = Literal["verify", "reset"]
