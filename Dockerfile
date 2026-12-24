# syntax=docker/dockerfile:1
FROM python:3.12-slim AS ffmpeg-build

RUN apt-get update && apt-get install -y --no-install-recommends build-essential libmp3lame-dev nasm xz-utils

ADD --checksum=sha256:d1406dea139dba8b99409d78222272fe25fe30cc5dad7e11c70874f45e4ed17f https://ffmpeg.org/releases/ffmpeg-7.1.6.tar.xz /tmp/ffmpeg.tar.xz

WORKDIR /tmp/ffmpeg
# RayNews uses local MP3/WAV and lossless FLAC intermediates for Podcast.
RUN tar -xJf /tmp/ffmpeg.tar.xz --strip-components=1 && \
    ./configure --disable-autodetect --disable-debug --disable-doc --disable-network \
      --disable-everything --disable-ffplay --disable-postproc --enable-small \
      --enable-libmp3lame --enable-protocol=file,pipe \
      --enable-indev=lavfi --enable-demuxer=concat,flac,mp3,wav \
      --enable-parser=flac,mpegaudio \
      --enable-decoder='adpcm_*,flac,mp1,mp2,mp3,mp3float,pcm_*' \
      --enable-encoder=flac,libmp3lame,pcm_s16le --enable-muxer=flac,mp3,null,wav \
      --enable-filter=adelay,afade,aformat,alimiter,amix,anull,anullsrc,apad,aresample,atrim,bandpass,loudnorm,silenceremove,sine,volume,volumedetect && \
    make -j"$(nproc)" ffmpeg ffprobe && \
    install -d /out/bin /out/licenses && \
    install -s -m 755 ffmpeg ffprobe /out/bin/ && \
    install -m 644 COPYING.LGPLv2.1 /out/licenses/

FROM python:3.12-slim

# Install nginx, process supervision, and timezone data for log timestamps
ENV TZ=Asia/Shanghai
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nginx supervisor util-linux tzdata libmp3lame0 && \
    rm -rf /var/lib/apt/lists/* && \
    rm -f /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default

COPY --from=ffmpeg-build /out/bin/ /usr/local/bin/
COPY --from=ffmpeg-build /out/licenses/ /usr/local/share/licenses/ffmpeg/
RUN ffmpeg -v error -f lavfi -i anullsrc -t 0.5 -c:a libmp3lame /tmp/raynews-ffmpeg-check.mp3 && \
    ffprobe -v error -show_entries stream=codec_name /tmp/raynews-ffmpeg-check.mp3 && \
    rm /tmp/raynews-ffmpeg-check.mp3

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

COPY *.py .
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY nginx-security-headers.conf /etc/nginx/snippets/raynews-security-headers.conf
COPY supervisord.conf /app/supervisord.conf
COPY frontend/ /usr/share/nginx/html/

RUN groupadd --system raynews && \
    useradd --system --gid raynews --create-home \
      --home-dir /home/raynews --shell /usr/sbin/nologin raynews && \
    mkdir -p /app/data /var/log/nginx /run/nginx && \
    chown -R raynews:raynews /app/data

ARG COMMIT_SHA=unknown
ARG FULL_VERSION_OVERRIDE=
COPY VERSION BETA_REVISION /app/
RUN VERSION=$(cat /app/VERSION) && \
    if [ -n "$FULL_VERSION_OVERRIDE" ]; then \
      FULL_VERSION="$FULL_VERSION_OVERRIDE"; \
      FULL_BUILD_VERSION="${FULL_VERSION_OVERRIDE}-${COMMIT_SHA}"; \
    else \
      BETA_REV=$(cat /app/BETA_REVISION) && \
      if [ "$BETA_REV" = "0" ]; then \
        FULL_VERSION="v${VERSION}"; \
      else \
        FULL_VERSION="v${VERSION}-beta.${BETA_REV}"; \
      fi; \
      FULL_BUILD_VERSION="${FULL_VERSION}-${COMMIT_SHA}"; \
    fi && \
    sed -i "s/{{VERSION}}/$VERSION/g" /usr/share/nginx/html/sw.js && \
    sed -i "s/{{COMMIT_SHA}}/$COMMIT_SHA/g" /usr/share/nginx/html/sw.js && \
    sed -i "s/{{FULL_BUILD_VERSION}}/$FULL_BUILD_VERSION/g" /usr/share/nginx/html/sw.js && \
    sed -i "s/{{FULL_VERSION}}/$FULL_VERSION/g" /usr/share/nginx/html/index.html && \
    sed -i "s/{{FULL_BUILD_VERSION}}/$FULL_BUILD_VERSION/g" /usr/share/nginx/html/index.html

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 80

CMD ["/entrypoint.sh"]
