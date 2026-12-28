# Note: Syntax directive commented out to avoid Docker Hub dependency
# # syntax=docker/dockerfile:1

### 1) deps stage: install and cache all dependencies ###
FROM node:24.24.0-alpine AS deps

# glibc compatibility for some native modules / prebuilt binaries
RUN apk add --no-cache libc6-compat

WORKDIR /app

# Copy lockfiles & package manifests
COPY package.json yarn.lock* package-lock.json* pnpm-lock.yaml* .npmrc* ./

# Install via the available package manager
RUN \
  if [ -f yarn.lock ]; then yarn install --frozen-lockfile; \
  elif [ -f package-lock.json ]; then npm ci; \
  elif [ -f pnpm-lock.yaml ]; then corepack enable pnpm && pnpm install --frozen-lockfile; \
  else echo "Lockfile not found." && exit 1; \
  fi


### 2) builder stage: bring down the build deps & build the app ###
FROM node:24.24.0-alpine AS builder

# Install only what’s needed to compile any native modules (e.g. SWC, image libs, etc.)
RUN apk add --no-cache libc6-compat python3 make g++

WORKDIR /app

# Copy node_modules from deps
COPY --from=deps /app/node_modules ./node_modules

# Copy rest of the project
COPY . .

# Build your Next.js app
RUN \
  if [ -f yarn.lock ]; then yarn build; \
  elif [ -f package-lock.json ]; then npm run build; \
  elif [ -f pnpm-lock.yaml ]; then corepack enable pnpm && pnpm build; \
  else echo "Lockfile not found." && exit 1; \
  fi


### 3) runner stage: production image ###
FROM node:24.24.0-alpine AS runner

WORKDIR /app
ENV NODE_ENV=production \
    PORT=3000 \
    NEXT_TELEMETRY_DISABLED=1 \
    NODE_OPTIONS="--max-old-space-size=512"

# Patch OS packages to their latest fixed version. The version check fails the
# build if busybox still has CVE-2026-124747 (#348).
RUN apk upgrade --no-cache \
 && apk info -e 'busybox>=1.38.0-r12'

# The standalone server only needs `node`. Remove the base image's bundled
# npm/npx/corepack (and the tar version it vendors, CVE-2026-59873) —
# nothing in this stage or entrypoint.sh invokes them.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack

# Create a non-root user
RUN addgroup --system nodejs && adduser --system --ingroup nodejs nextjs

# Copy built output from builder
COPY --from=builder /app/public ./public
COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static

# Entrypoint
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# 🔧 Make sure the runtime user can write the file your entrypoint creates
RUN mkdir -p /app/public && chown -R nextjs:nodejs /app

USER nextjs

EXPOSE 3000
ENTRYPOINT ["/entrypoint.sh"]
CMD ["node", "server.js"]

