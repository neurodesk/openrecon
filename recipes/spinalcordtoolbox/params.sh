#!/bin/bash
# build image here: https://github.com/NeuroDesk/neurocontainers and add mrd server instructions: https://www.neurodesk.org/docs/getting-started/neurocontainers/openrecon/
# specify the repostiory and name of the docker image: https://hub.docker.com/orgs/vnmd/repositories
export toolName=spinalcordtoolbox
export version=7.3.0
export openrecon_version=7.3.5
export baseDockerImage=vnmd/${toolName}_${version}
# this image is build based on 
# https://github.com/neurodesk/neurocontainers/blob/main/recipes/spinalcordtoolbox/build.yaml
# source .venv/bin/activate
# cd recipes/spinalcordtoolbox
# /bin/bash ../build.sh --local-cache