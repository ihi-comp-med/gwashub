# gwashub/base-r: gwashub/base plus R with data.table and jsonlite, for steps written in R.
# Fixed versions: the build stops if Debian replaces one, so that an update is a decision (CONTRIBUTING.md, section 4).
FROM gwashub/base
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
        r-base-core=4.5.0-3 r-cran-data.table=1.17.0+dfsg-1 r-cran-jsonlite=1.9.1+dfsg-1 \
    && rm -rf /var/lib/apt/lists/*
USER gwashub
