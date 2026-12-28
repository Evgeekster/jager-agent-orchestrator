"""Fake keys, assembled at run time so that no secret scanner flags this repository."""
import base64
import hashlib

BODY = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5"
GITHUB = "gh" + "p_" + BODY
GITHUB_FINE = "github" + "_pat_" + BODY + BODY
ANTHROPIC = "sk-" + "ant-oat01-" + BODY
AWS = "AKI" + "A" + "ABCDEFGHIJKLMNOP"
GOOGLE = "AI" + "za" + BODY[:35]
SLACK = "xo" + "xb-1234567890-" + BODY
TELEGRAM = "123456789" + ":" + BODY[:35]
GITLAB = "gl" + "pat-" + BODY[:20]
NPM = "np" + "m_" + BODY
OPENAI = "sk-" + "proj-" + BODY
STRIPE = "sk" + "_live_" + BODY[:24]
STRIPE_RESTRICTED = "rk" + "_live_" + BODY[:24]
URL_PASSWORD = "Tr0ub4dor" + "-91"
URL = "postgres://app:" + URL_PASSWORD + "@db.prod.internal/x"
PEM_BODY = [base64.b64encode(hashlib.sha384(bytes([i])).digest()).decode() for i in range(3)] + ["c2hvcnQ="]
PEM_HEAD, PEM_TAIL = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
PEM = "\n".join([PEM_HEAD, *PEM_BODY, PEM_TAIL])
ALL = {"GITHUB": GITHUB, "GITHUB_FINE": GITHUB_FINE, "ANTHROPIC": ANTHROPIC, "AWS": AWS, "GOOGLE": GOOGLE,
       "SLACK": SLACK, "TELEGRAM": TELEGRAM, "PEM": PEM,
       "GITLAB": GITLAB, "NPM": NPM, "OPENAI": OPENAI, "STRIPE": STRIPE, "STRIPE_RESTRICTED": STRIPE_RESTRICTED,
       "URL": URL}
