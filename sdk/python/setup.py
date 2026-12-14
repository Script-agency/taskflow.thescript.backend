from setuptools import find_packages, setup

setup(
    name="taskflow-ext",
    version="1.1.0",
    description="Python SDK for TASKFLOW CRM extensions",
    packages=find_packages(),
    python_requires=">=3.9",
    install_requires=[
        "requests>=2.31.0",
        "pydantic>=2.0.0",
    ],
)