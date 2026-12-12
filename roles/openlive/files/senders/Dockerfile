FROM alpine:3.20
RUN apk add --no-cache ffmpeg python3
COPY senders.py /senders.py
USER nobody
ENTRYPOINT ["python3", "-u", "/senders.py"]
