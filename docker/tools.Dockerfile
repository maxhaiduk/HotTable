# psql, pgbench, watch and Python with psycopg (and PyYAML for lab.yaml) for the lab scripts.
FROM postgres:17

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-psycopg python3-yaml procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /lab
