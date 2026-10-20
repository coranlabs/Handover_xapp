# Copyright 2025-2026 coRAN LABS Private Limited
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Fetch RMR and E2AP shared libraries from O-RAN SC packagecloud.
FROM python:3.8-slim AS libs

RUN apt-get clean -y && apt-get update -y && apt-get install -y wget

ARG RMR_VERSION=4.9.4
ARG RMR_LIB_URL=https://packagecloud.io/o-ran-sc/release/packages/debian/stretch/rmr_${RMR_VERSION}_amd64.deb/download.deb
RUN wget --content-disposition ${RMR_LIB_URL} && dpkg -i rmr_${RMR_VERSION}_amd64.deb

ARG E2AP_VERSION=1.1.0
ARG E2AP_LIB_URL=https://packagecloud.io/o-ran-sc/release/packages/debian/stretch/riclibe2ap_${E2AP_VERSION}_amd64.deb/download.deb
RUN wget --content-disposition ${E2AP_LIB_URL} && dpkg -i riclibe2ap_${E2AP_VERSION}_amd64.deb

FROM python:3.8-slim

RUN apt-get clean -y && apt-get update -y && apt-get install -y git curl && \
    rm -rf /var/lib/apt/lists/*

ARG RMR_VERSION=4.9.4
ARG E2AP_VERSION=1.1.0
COPY --from=libs /usr/local/lib/librmr_si.so.${RMR_VERSION} /usr/local/lib/librmr_si.so
COPY --from=libs /usr/local/lib/libriclibe2ap.so.${E2AP_VERSION} /usr/local/lib/libriclibe2ap.so
RUN chmod 755 /usr/local/lib/librmr_si.so /usr/local/lib/libriclibe2ap.so
ENV LD_LIBRARY_PATH=/lib:/usr/lib:/usr/local/lib

RUN pip install --upgrade pip && \
    pip install certifi six python_dateutil setuptools urllib3 logger requests \
                inotify_simple mdclogpy msgpack ricsdl asn1tools

# O-RAN SC Python xApp framework, pinned, with the upstream compatibility patch.
WORKDIR /opt
ARG XAPP_FRAME_COMMIT=7fb94911c4197e6c0c93d20bc2e6e73d9444d14f
RUN git clone https://github.com/o-ran-sc/ric-plt-xapp-frame-py.git && \
    cd ric-plt-xapp-frame-py && git checkout ${XAPP_FRAME_COMMIT}
COPY docker/ric-plt-xapp-frame-py.patch /opt/ric-plt-xapp-frame-py/
RUN cd /opt/ric-plt-xapp-frame-py && git apply ric-plt-xapp-frame-py.patch && \
    pip install -e /opt/ric-plt-xapp-frame-py

WORKDIR /opt/xapp
COPY src/ /opt/xapp/
COPY init/config-file.json /opt/xapp/config-file.json
COPY init/route.rt /opt/route/route.rt
ENV RMR_SEED_RT=/opt/route/route.rt

CMD ["python3", "-u", "ho_xapp.py"]
