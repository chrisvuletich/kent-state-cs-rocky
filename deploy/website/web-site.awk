# Extend only the API-only site's HTTPS fallback. Keep ACME, TLS, rate limits
# and both exact API locations unchanged.
NR == 1 && $0 == "# Managed by Rocky API-only bootstrap v1" {
    managed++
    print "# Managed by Rocky website bootstrap v1"
    next
}
/^    location = \/v1\/models \{$/ { models++ }
/^    location = \/v1\/responses \{$/ { responses++ }
/^    location \^~ \/\.well-known\/acme-challenge\// { acme++ }
$0 == "    location / { return 404; }" {
    fallback++
    print "    location / {"
    print "        proxy_pass http://127.0.0.1:8000;"
    print "        proxy_http_version 1.1;"
    print "        proxy_set_header Host rocky.cs.kent.edu;"
    print "        proxy_set_header X-Real-IP $remote_addr;"
    print "        proxy_set_header X-Forwarded-For $remote_addr;"
    print "        proxy_set_header X-Forwarded-Proto https;"
    print "        proxy_set_header X-Rocky-Internal-Secret \"\";"
    print "        proxy_set_header X-Rocky-User-Id \"\";"
    print "        proxy_set_header X-Rocky-User-Email \"\";"
    print "        proxy_set_header X-Rocky-User-Name \"\";"
    print "        proxy_set_header X-Rocky-User-Is-Admin \"\";"
    print "        proxy_buffering off;"
    print "        proxy_read_timeout 360s;"
    print "        proxy_send_timeout 360s;"
    print "    }"
    next
}
{ print }
END {
    if (managed != 1 || models != 1 || responses != 1 || acme != 1 || fallback != 1)
        exit 1
}
