# Node 20 is end-of-life; vite 8 needs ^20.19 || >=22.12.
FROM node:22-alpine AS build-stage
WORKDIR /app
COPY package*.json ./
# `npm ci` installs exactly what package-lock.json records. `npm install`
# re-resolves the tree, which broke under a newer bundled npm
# ("Cannot read properties of null (reading 'edgesOut')").
RUN npm ci
COPY . .
RUN npm run build

FROM nginx:stable-alpine AS production-stage
COPY --from=build-stage /app/dist /usr/share/nginx/html
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
