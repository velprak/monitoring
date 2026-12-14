# insights - one image: the Insights API and its pages (service status, tenant-filtered logs).
# Python standard library only: nothing is downloaded at build time except the base image.
FROM python:3.13-alpine
RUN apk add --no-cache tzdata
COPY app/ /opt/insights/app/
COPY ui/  /opt/insights/ui/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 INSIGHTS_DATA=/data
VOLUME ["/data"]
EXPOSE 9420
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9420/healthz',timeout=4).status==200 else 1)"
ENTRYPOINT ["python3", "/opt/insights/app/insights.py"]
