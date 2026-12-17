FROM nginx:1.27-alpine

COPY deploy/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY deploy/nginx/web-proxy.conf deploy/nginx/web-auth.conf /etc/nginx/includes/
COPY deploy/nginx/10-render-web-access.sh /docker-entrypoint.d/10-render-web-access.sh
COPY deploy/nginx/error-pages/ /usr/share/nginx/html/errors/

RUN chmod +x /docker-entrypoint.d/10-render-web-access.sh
