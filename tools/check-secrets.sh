#!/usr/bin/env bash
# RULE 0 scan: catch site-specific values typed into TRACKED files.
# .gitignore is the real protection; this catches what gitignore cannot.
set -uo pipefail
cd "$(dirname "$0")/.."

fail=0
tracked() { git ls-files -z 2>/dev/null; }

# Private IPv4 ranges, excluding the RFC 5737 documentation block used in examples.
if tracked | xargs -0 grep -nE '\b(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9]+\.[0-9]+' \
     2>/dev/null | grep -v '192\.0\.2\.'; then
  echo "^^ a private IP address is in a tracked file (RULE 0)"; fail=1
fi

# MAC addresses, excluding the RFC 7042 documentation block used in examples and tests.
if tracked | xargs -0 grep -nE '\b([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b' 2>/dev/null \
     | grep -vi '00:00:5e:00:53:'; then
  echo "^^ a MAC address is in a tracked file (RULE 0)"; fail=1
fi

# Credential-shaped assignments. Only a QUOTED LITERAL counts: `password=os.environ.get(NAME)`
# is reading a variable name, not carrying a secret, and flagging it would train people to
# ignore this check — which is worse than not having it.
if tracked | xargs -0 grep -nEi \
     '(password|passwd|secret|token|api[_-]?key)[[:space:]]*[:=][[:space:]]*"[^"$]{8,}"' \
     2>/dev/null | grep -viE 'changeme|placeholder|example|your[_-]|xxx+'; then
  echo "^^ something credential-shaped is in a tracked file (RULE 0)"; fail=1
fi

if [ "$fail" -eq 0 ]; then echo "check: clean"; fi
exit $fail
