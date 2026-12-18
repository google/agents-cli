# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""ACC backend: the `hub` command group and its local HTTP server.

`hub serve` serves the built ACC UI at `/` and JSON routes under `/api/v1`.
Each route lives in its own module under `hub/routes/` and is discovered at
startup, so adding a route never edits a shared file.
"""
