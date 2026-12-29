# Page Scheduler

Schedule reels, photos, carousels and text posts to your own Facebook Pages and Instagram accounts. It runs on your computer and posts through your own Meta app. There is no subscription and no other company in between.

- One dashboard for all your pages
- Daily posting times per page, or a fixed date and time
- Many posts at once from a CSV file
- Facebook and Instagram are tracked separately, so one can fail without affecting the other

**Your computer has to be on, awake and online at posting time.** A post that is more than 60 minutes late is not sent. It is marked as missed and you decide what to do with it.

This version hasn't been tested with real posts yet, so start with one photo and one reel and check that they look right on the page.

## Start it

### Get the app

On the GitHub page, click **Code**, then **Download ZIP**. Unzip it and put the folder somewhere it can stay, for example in Documents.

Now open a terminal in that folder:

- **Mac:** open the Terminal app, type `cd` and a space, drag the folder into the window and press Enter.
- **Windows:** open the folder, click the address bar at the top, type `cmd` and press Enter.

All commands below are typed there.

### Make your settings file

Copy the example file to a new file called `.env`.

On Mac or Linux:

```
cp .env.example .env
```

On Windows:

```
copy .env.example .env
```

Then open it with `open -e .env` on a Mac or `notepad .env` on Windows. Finder hides files that start with a dot. Press Cmd, Shift and the full stop key together to see them.

Set `TIMEZONE` to yours, for example `Europe/London`. Use a name from [this list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones). The app ID and secret come later, from [docs/META-SETUP.md](docs/META-SETUP.md).

### With Docker (easiest to keep running)

Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) and open it, then run this in the folder:

```
docker compose up -d --build
```

It starts again by itself whenever Docker starts. Stop it with `docker compose down`. Your posts are kept. Run the first command again after you change `.env`. If Docker complains about `format`, your version is too old. Update Docker Desktop. You need Docker Compose 2.30 or newer. If your password has a `$` in it, Docker may warn that a variable is not set. You can ignore that, the password still works.

### With Python

You need Python 3.10 or newer. Check which one you have with `python3 --version` on Mac or Linux, or `py --version` on Windows. If it is missing or older, get it from [python.org](https://www.python.org/downloads/).

On Mac or Linux:

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app
```

On Windows:

```
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\uvicorn app.main:app
```

Keep the window open. Closing it stops the app. Next time you only need the last line. After you change `.env`, press Ctrl and C to stop the app and run the last line again.

Then open [localhost:8000](http://localhost:8000).

Use Docker or Python, not both at once. Only one copy can run on the same `data` folder, otherwise posts could go out twice. A second copy stops with a message. After a crash, the next start can take up to 30 seconds, because the app first makes sure that no other copy is running.

## Connect your pages

Follow [docs/META-SETUP.md](docs/META-SETUP.md) once. It goes from creating the Meta app to the first test post.

To add a page or fix an expired login later, click **Reconnect**. Daily times and scheduled posts stay as they are.

To stop using a page, click **Remove** next to it. Its scheduled posts are cancelled and its access token is deleted from your computer. Past posts stay in the list, and nothing is deleted on Facebook or Instagram. Connecting the page again brings it back with its daily times.

## Post

Pick files or drop them in, write a caption, tick the pages, and choose Facebook, Instagram or both.

- One video becomes a reel. One image becomes a photo. Two to ten images become a carousel, in the order shown.
- Text without a file goes to Facebook only. Instagram has no text posts.
- Files can be jpg, png, webp, mp4 or mov. Use vertical video, 9:16.
- Facebook takes reels from 3 to 90 seconds, and Instagram takes images from 4:5 to 1.91:1. The form warns you about files outside these limits, but you can still try.
- Meta allows 30 reels per Facebook Page in 24 hours through apps like this one. Page Scheduler doesn't count them for you.
- Instagram captions can have up to 2200 characters.

**Daily times.** Click **Set times** next to a page and enter times like `09:00, 13:00, 18:30`. Once a page has times, the button says **Edit times**. A post without a date takes the next free one. Changing the times doesn't move posts that are already scheduled.

Up to four pages are served at the same time. Posts for the same page go out one after another.

## Many posts from a CSV file

1. Copy your images and videos into the folder `data/inbox`. The app makes this folder at the first start.
2. Make a CSV file like [examples/posts.csv](examples/posts.csv).
3. Click **Import CSV**, choose the file and click **Import posts**.

| Column | What to write |
| --- | --- |
| `when` | Year, month, day and a 24-hour time, like `2035-01-15 18:00`. A date without a time is refused. Leave it empty for the next free time |
| `pages` | The page name. Several pages: `Page one\|Page two`. Every page: `all` |
| `platforms` | `facebook`, `instagram` or `facebook+instagram` |
| `caption` | The text. Put it in "quotes" if it has a comma or several lines |
| `files` | File names from the inbox folder. Several images: `a.jpg\|b.jpg` |

The file has to use commas and UTF-8. In Excel, choose "CSV UTF-8". If your Excel separates with another sign, Google Sheets makes the right kind.

If one row has a mistake, nothing is imported and you see which row it was. If you import a file again after it worked, every post is made twice.

The app copies the files, so you can empty the inbox after an import. Keep your originals somewhere else first, because the app turns images into JPEG and makes big ones smaller.

## What each status means

| Status | Meaning | What to do |
| --- | --- | --- |
| Scheduled | Waiting for its time | Nothing. You can move or cancel it |
| Posting now | Being sent. A video can take several minutes | Wait |
| Posted | Facebook or Instagram accepted it | Nothing |
| Failed | It was not posted. The reason is shown | Fix the reason, then **Send again** |
| Missed | The app was off or busy for too long | **Send again**, now or at another time |
| Check page | The result is not known, so the post may be live or still appear | Look at the page first. Only send it again if it isn't there. For a Facebook reel, the app also asks Facebook before it sends anything |
| Cancelled | You cancelled it or removed the page | Nothing |

## Where your things are kept

Everything is in the folder `data` on your computer:

- `data/app.db` holds your posts and the access tokens for your pages. **Anyone who has this file can post to your pages.** Don't share it or put it online.
- `data/media` holds copies of your images and videos. They are kept after posting.
- `data/inbox` is for CSV imports.

Your app secret is in `.env`. Git ignores both `.env` and `data`, so they stay out of the repository.

For a backup, stop the app, then copy the `data` folder and the `.env` file. Keep the copy private, because it holds your tokens and your app secret.

To cut the connection completely, stop the app, delete `data/app.db` and remove the app in your Facebook settings. This also deletes your schedule and history.

## Use it from another place

The app is made for `localhost`, where only your computer can open it. Running it on a server is for people who have done that before. The app doesn't do https by itself. It needs a proxy in front of it, such as [Caddy](https://caddyserver.com/) or nginx, that handles https and passes requests on to `127.0.0.1:8000`.

- Set `DASHBOARD_PASSWORD` before you make it reachable. At login, any username works. If a public address is set, the app doesn't start without a password. If there is no password, it also refuses requests that a proxy marks as forwarded. Not every proxy marks them, so don't rely on that.
- Set `REDIRECT_URI` to `https://your-address/auth/callback`, and add the same address in your Meta app.
- You can also set `PUBLIC_BASE_URL` to `https://your-address`. Instagram then picks up images directly from the app. Files at `/media/` can be opened without the password by anyone who knows their long random name.

## If it doesn't work

- **It doesn't start.** The last line tells you which setting in `.env` to fix. With Docker, you see it with `docker compose logs`.
- **See what happened.** With Docker, run `docker compose logs`. With Python, look at the window it runs in.
- **"This address is not allowed".** Open the app at `http://localhost:8000`.
- **"Page Scheduler is already running with this data folder".** Another copy is open. Stop it with `docker compose down` or by closing its window.
- **Images fail on Instagram.** Instagram only takes images from a public link. Without `PUBLIC_BASE_URL`, the app first puts each image on your Facebook Page as an unpublished photo and gives Instagram that link. Meta's documentation doesn't confirm this way. The documented way is `PUBLIC_BASE_URL`, which needs a public https address.

This app never deletes anything from Facebook or Instagram.
