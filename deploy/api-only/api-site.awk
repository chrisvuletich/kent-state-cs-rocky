# Input 1: ACME challenge server. Input 2: tracked production site template.
NR == FNR { print; next }
/^limit_req_zone / { print; zone++; next }
/^server \{/ { block++ }
block != 2 { next }
/^    listen .* ssl http2;/ {
    sub(" ssl http2;", " ssl;")
    print
    if (!http2++) print "    http2 on;"
    next
}
/^    location = \/v1\/responses \{/ { responses++ }
/^    location = \/v1\/models \{/ { models++ }
/^    location \/ \{/ { skip = 1; print "    location / { return 404; }"; root++; next }
skip && /^    }/ { skip = 0; next }
!skip { print }
END {
    if (zone != 1 || block != 2 || responses != 1 || models != 1 || root != 1 || skip)
        exit 1
}
