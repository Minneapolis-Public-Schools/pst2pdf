# Security policy

pst2pdf opens untrusted files (every attachment in a mail archive) and
produces documents that people redact and release. A security problem here
can mean private information reaching the public, so reports are welcome.

## Supported versions

Fixes go into the latest version on the `main` branch. Older versions do not
receive fixes, so update before reporting if you can.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it
privately through GitHub instead: on the repository’s **Security** tab,
choose **Report a vulnerability**.

Include what you ran, what happened, and what you expected. A small sample
file that shows the problem helps most. **Never send a real mail archive** or
anything else containing real people’s information. Build a sample with
invented names and content.

This is a small project maintained on a best-effort basis. Reports are answered as
soon as possible, but there is no guaranteed response time. Once a fix is
released, you are welcome to be credited in its notes.

## What counts as a security issue

* **Content outside the visible page.** Any way for text from an archive to
  end up in a volume where Acrobat’s redaction cannot reach it: document
  metadata, bookmarks, link targets, alt text, form fields, embedded files,
  hidden text, or anything else redaction does not show.
* **A network connection during a conversion**, or any way for archive
  content to cause one.
* **Escaping the container’s limits.** A crafted archive or attachment that
  reads or writes files beyond what the script mounts, or gains privileges.
* **Kept-back material in a release.** For example, the original attachments
  in a production zip, pre-marked terms appearing in START HERE or the
  manifest, or the Purview query appearing in a volume.
* **Silent omissions.** A message or attachment missing from the volumes with
  no note or exceptions entry saying so. A production that looks complete but
  is not is a legal risk even when nothing leaks.
* **A crafted file that hangs a run or exhausts the machine** despite the
  time and size limits below.

## What does not

* **Vulnerabilities in LibreOffice, readpst, libpff, WeasyPrint, Debian or Python
  libraries** belong to those projects. Please report them there, and let
  us know if the image needs to pick up a fix.
* **The Docker runtime and the host operating system.**
* **Running the image without the restrictions the script applies.** See
  [PRIVACY.md](PRIVACY.md).
* **A pre-mark that misses a name.** Pre-marks are proposals, and the
  reviewer checks every page. That is still worth an ordinary issue.

## How attachments are handled

* The container runs with no network, no Linux capabilities, no privilege
  escalation, a process limit and your own user account. The archive and any
  terms, decisions or search report file are mounted read-only (from a
  report folder, only its Summary CSV).
* A second .pst library, libpff, reads the organizers and attendees of
  calendar items, and the items readpst skips. Each job has a process of its
  own, stopped after 15 and 30 minutes. If one fails, the run goes on, and
  START HERE counts the calendar items without people and the items that could
  not be read. Files attached to an item libpff does not know, such as a Teams
  message, are read by pst2pdf’s own code in the second of those processes.
* Laying out a message or an attached web page is given up after five minutes,
  except for attachments with `--jobs 1`.
* LibreOffice runs headless with a fresh profile for every file, with macros
  disabled, and is stopped after 120 seconds. A spreadsheet takes up to three
  such runs, and a presentation or a Word document up to two. It can open the system’s own
  files and the folder of the attachment it is converting, and nothing else,
  so a document that names another file (another message’s page, say) gets
  nothing. The Linux kernel enforces this (Landlock, in 5.13 and later). On a
  kernel without it the run goes on and logs a warning, and message pages
  still sit in a folder with a random name.
* An attachment over 100 MB is not converted, and one that converts to more
  than 2,000 pages is not included. Each gets a page saying why, and a line
  in the exceptions table.
* Attached PDFs and LibreOffice’s output are rebuilt page by page with
  scripts, form fields, annotations, embedded files and metadata removed.
  What an annotation or form field shows is first drawn onto the page, and the
  text of notes, hidden ones included, and the names of embedded files are
  printed on a page added at the end, where a reviewer can see and redact them.
  Replacement and alternate text, layer names, comments, objects a page lists
  but never draws, and metadata inside JPEG and JPEG 2000 pictures go too.
* The cropped-off parts of pictures in Office files are painted over. This
  does not cover drawings (EMF, SVG) or picture formats it cannot rewrite,
  which are named on START HERE and in the manifest, and pictures in attached PDFs are left as
  they are.
* Three things in an attached PDF stay, because they can be part of the
  evidence or are needed to search it: content outside a page’s crop box, text
  drawn in the background’s color, and the invisible text layer of a scan.
  Acrobat’s “Sanitize and remove hidden information” is the step for those.
  A page whose drawing instructions cannot be read is also kept as it is, and
  START HERE names the attachment.
* Message bodies lose scripts, style blocks, frames, forms and alt text.
  Links are printed as visible text, and remote resources are never fetched.
