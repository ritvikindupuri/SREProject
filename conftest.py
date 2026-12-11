import os

# Keep unit tests from loading a kubeconfig and patching a real cluster.
os.environ["COREOPS_K8S_AUTOLOAD"] = "0"
