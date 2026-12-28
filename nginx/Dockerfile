
FROM nginx:alpine AS runtime

# Pick up Alpine's already-published security fixes (e.g. libexpat) on every rebuild
# The version check fails the build if busybox still has CVE-2026-124747 (#348).
RUN apk upgrade --no-cache \
 && apk info -e 'busybox>=1.37.0-r35'

COPY nginx.conf.envsubst /etc/nginx/nginx.conf.envsubst
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

# Copy loading page
COPY loading.html /usr/share/nginx/html/loading.html

EXPOSE 80

ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["nginx", "-g", "daemon off;"]
