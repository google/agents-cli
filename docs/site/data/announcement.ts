// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Site-wide promotional announcement bar shown above the sticky header.
// Set `announcement` to `null` when no announcement is active, or change `id`
// to show a new announcement to visitors who dismissed a previous one.
import { withBase } from '../lib/docs';

export type Announcement = {
  id: string;
  text: string;
  linkLabel: string;
  href: string;
  dismissible?: boolean;
};

export const announcement: Announcement | null = {
  id: 'agents-cli-2.0-alpha',
  text: 'Agents CLI 2.0 alpha is out, featuring Agent Command Center.',
  linkLabel: "See what's new",
  href: withBase('/reference/whats-new-2.0/'),
  dismissible: true,
};
