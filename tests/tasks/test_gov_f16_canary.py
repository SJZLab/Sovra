#!/usr/bin/env python3
"""GOV-F16 CI proof only (removed before merge): a proof that always fails, so its one leg fails
and ci-verdict goes red."""

import sys

print("GOV-F16 canary: failing on purpose")
sys.exit(1)
