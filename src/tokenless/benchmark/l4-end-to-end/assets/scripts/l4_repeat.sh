#!/usr/bin/env bash
# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

# Source before building any sweep, ledger or status path. Avoid shell
# arithmetic so even indices larger than a machine integer stay exact, and
# enumerate ASCII digits instead of ranges so locale collation cannot match
# non-ASCII digits.
if [[ ${L4_REPEAT:-1} =~ ^0*([123456789][0123456789]*|0)$ ]]; then
    L4_REPEAT=${BASH_REMATCH[1]}
else
    echo "L4_REPEAT must contain only ASCII decimal digits" >&2
    return 2
fi
