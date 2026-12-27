FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bmw_cardata.py .
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8898
ENTRYPOINT ["python3", "bmw_cardata.py"]
CMD ["run"]
