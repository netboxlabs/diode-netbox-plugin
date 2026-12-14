# docker-compose passes NETBOX_VERSION as an image tag. It is declared and left
# unused while the image is pinned by digest.
ARG NETBOX_VERSION
# netboxcommunity/netbox:feature-5.1.2, built 2026-12-11 from NetBox's `feature`
# branch: a NetBox 4.8 pre-release snapshot that reports itself as 4.7.7.
# Move to the official v4.8.0-beta1 image when it is published.
FROM netboxcommunity/netbox@sha256:4442539c9cb53e686f4faf94405e9f6804891eaa17b42b93341f5336f158decb

COPY common/netbox/configuration/ /etc/netbox/config/
RUN chmod 755 /etc/netbox/config/* && \
    chown netbox:root /etc/netbox/config/*

COPY common/netbox/local_settings.py /opt/netbox/netbox/netbox/local_settings.py
RUN chmod 755 /opt/netbox/netbox/netbox/local_settings.py && \
    chown netbox:root /opt/netbox/netbox/netbox/local_settings.py

COPY v4.8.x/requirements-diode-netbox-plugin.txt /opt/netbox/
ENV VIRTUAL_ENV=/opt/netbox/venv
RUN /usr/local/bin/uv pip install -r /opt/netbox/requirements-diode-netbox-plugin.txt
