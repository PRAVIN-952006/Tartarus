.PHONY: up down logs reset

# Build and start all five development services (web, api, worker, redis, mongo).
up:
	docker compose up --build

# Stop and remove containers and the default network (preserves named volumes).
down:
	docker compose down

# Follow logs from all running services.
logs:
	docker compose logs -f

# WARNING: Destructive — stops containers and deletes the named development
# volumes (mongo_data and uploads_data) along with all stored data.
reset:
	docker compose down -v --remove-orphans
