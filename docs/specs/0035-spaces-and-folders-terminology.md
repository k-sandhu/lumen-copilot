# Spec 0035 — Spaces and Folders terminology

The December 11, 2026 decision for [#992](https://github.com/k-sandhu/lumen-copilot/issues/992)
names the top-level groups for documents and uploads **Spaces**. **Folders** are
nested groups inside a Space. [#959](https://github.com/k-sandhu/lumen-copilot/issues/959)
owns nesting and movement. The connected systems that supply documents are
**Sources**. A folder selected from Google Drive is a **Drive folder**.

## Current interface

Use **Spaces** in primary navigation and the command palette for the existing
document destination. The destination retains `/documents`. **Documents** and
**All documents** still describe features that display files across Spaces.
Apply **Space** and **Spaces** to labels, prompts, scoped search and assistant
filters, upload guidance, accessible names, validation and empty or error
messages that refer to the top-level groups. Keep the current flat list and
its existing create, rename and delete actions. Folder controls become
available with hierarchy support in #959.

Use the existing document and source permissions from
[spec 0004](0004-security-and-domain-invariants.md). Keep collection IDs, request
fields, URLs, saved scopes and audit action identifiers compatible. Render
user-provided names and content verbatim, including names that contain the
words "collection", "folder" or "space".

## Acceptance checks

- Follow the Spaces navigation link and choose a named Space with the keyboard
  at a narrow viewport. Escape restores focus to **Choose space**.
- Create, rename and delete a Space with the existing collection requests.
  Check the original name on read-back and the copy on errors and confirmations.
- Filter search, select an assistant knowledge scope and read the chat scope
  hints. Check that existing collection values still reach the API.
- Verify the Sources labels refer to connected systems and distinguish Drive
  folders. The flat document view offers only the current Space controls.
