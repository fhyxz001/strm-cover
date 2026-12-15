FROM alpine:3.20
# 只装 python3（阿里云源）；ffmpeg 用宿主机挂载的静态二进制，不再下载
RUN sed -i 's|dl-cdn.alpinelinux.org|mirrors.aliyun.com|g' /etc/apk/repositories \
 && apk add --no-cache python3
WORKDIR /app
COPY app.py index.html ./
ENV MEDIA_DIR=/media PATH=/opt/ffmpeg:$PATH
EXPOSE 8090
CMD ["python3", "app.py"]
