FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# This image is a public copy: the app and the flight list it is handed, with no back office
# and no scanner API. Set GOWILD_MIRROR=0 on the host to run the whole thing there instead.
ENV GOWILD_MIRROR=1

EXPOSE 8000

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
