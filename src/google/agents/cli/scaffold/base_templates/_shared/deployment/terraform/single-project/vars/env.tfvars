# Project name used for resource naming
project_name = "{{ cookiecutter.project_name | replace('_', '-') }}"

# Your Google Cloud project id
project_id = "{{ cookiecutter.google_cloud_project }}"

# The Google Cloud region you will use to deploy the infrastructure
region = "{{cookiecutter.default_region}}"
