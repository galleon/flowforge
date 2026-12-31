FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
ARG VITE_GIT_SHA=dev
RUN npm run build && echo "$VITE_GIT_SHA" > dist/revision.txt

FROM nginx:1.27-alpine
ENV FLOWFORGE_TRUSTED_PROXY=127.0.0.1 NGINX_ENVSUBST_FILTER=^FLOWFORGE_TRUSTED_PROXY$
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
