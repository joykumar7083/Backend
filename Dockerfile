# NOTE: backend needs Docker access to manage bot containers.
# On the shared VPS the systemd route (deploy/) is simpler and avoids
# mounting docker.sock into a container. This image is for a future
# own-VPS setup where you accept that trade-off.
FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
EXPOSE 8787
CMD ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8787"]
