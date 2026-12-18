#!/bin/bash
# build image here: https://github.com/NeuroDesk/neurocontainers and add mrd server instructions: https://www.neurodesk.org/docs/getting-started/neurocontainers/openrecon/
# specify the repostiory and name of the docker image: https://hub.docker.com/orgs/vnmd/repositories
export toolName=musclemap
export version=1.4.0
export openrecon_version=1.4.1
export baseDockerImage=docker.io/vnmd/${toolName}_${version}:20261217
# this image is build based on 
# https://github.com/neurodesk/neurocontainers/blob/main/recipes/musclemap/build.yaml
# source .venv/bin/activate
# cd recipes/musclemap
# /bin/bash ../build.sh --local-cache
