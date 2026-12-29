# Set up your Meta app

Page Scheduler posts through a Meta app that you create and own. You do this once. The order matters: connect your pages first, publish the Meta app after that.

Meta changes its screens now and then, so a button may have a slightly different name. The dashboard steps were checked in December 2026.

## Before you start

- A Facebook account with full access to the pages you want to post to.
- For Instagram: a professional account (business or creator) that is linked to the Facebook Page. A personal Instagram account can't be used this way.
- Page Scheduler downloaded on your computer, with a `.env` file. The [README](../README.md) shows how to make it.
- A web address for your privacy policy. You need it in step 7.

You don't need Meta's App Review if you only post to your own pages and your Facebook account has a role on the app. You get that role by creating the app.

## 1. Create the app

Open [developers.facebook.com/apps/creation](https://developers.facebook.com/apps/creation/) and log in. If this is your first time, Meta asks you to register as a developer.

1. **App details.** Enter a name and your contact email. Don't use "Facebook", "FB" or "Instagram" in the name.
2. **Use cases.** The first list doesn't show the two you need. Click the filter **Content management**, then tick both of these:
   - **Manage messaging & content on Instagram**
   - **Manage everything on your Page**
3. **Business.** Choose **I don't want to connect a business portfolio yet.**
4. **Requirements.** It should say that no requirements were identified.
5. **Overview.** Check the details and click **Create app**. This agrees to Meta's Platform Terms and Developer Policies, so read them first.

## 2. Add the permissions

Some permissions are already on. You have to add four more.

1. Go to **Use cases**, find **Manage everything on your Page**, then click **Customize** and **Permissions and features**. Click **Add** next to:
   - `pages_manage_posts`
   - `pages_read_engagement` (a small window opens, click **Add** again)
2. Go back to **Use cases**, find **Manage messaging & content on Instagram**, then click **Customize** and **Permissions and features**. Click **Add** next to:
   - `instagram_basic`
   - `instagram_content_publish`

Each one shows **Ready for testing** once it is added. These three should already be on: `business_management`, `pages_show_list` and `public_profile`.

Meta labels "API setup with Facebook login" for Instagram as legacy and recommends "Unified login". The older way still works, and it is the one this app uses.

## 3. Copy the app ID and secret

1. In the Meta app, open **App settings > Basic**.
2. Copy the **App ID**. Click **Show** next to **App secret** and copy that too.
3. Put both in the `.env` file:

   ```
   META_APP_ID=your app ID
   META_APP_SECRET=your app secret
   ```

4. Start Page Scheduler, or restart it if it was running. With Docker, use `docker compose up -d --build`. A plain `docker compose restart` does not read `.env` again.

Treat the secret like a password. Don't send it to anyone and don't show it in a video.

## 4. The login address

If you use the app at `http://localhost:8000`, there is nothing to do here. Meta allows `http://localhost` addresses by itself, but only while the app is not published. If you try to add one, Meta refuses it and says so.

If you run the app on a public address, add that address under **Facebook Login for Business > Settings > Valid OAuth Redirect URIs**. It has to start with `https://` and match `REDIRECT_URI` in `.env` exactly.

## 5. Connect your pages

Do this while the Meta app is still unpublished.

1. Open [localhost:8000](http://localhost:8000) and click **Connect pages**, then **Continue with Facebook**.
2. Log in with the Facebook account that created the Meta app.
3. Tick every page and every Instagram account you want to post to, and allow everything it asks for.
4. You come back to Page Scheduler and your pages are listed on the left. Check that each one shows its Instagram name.

**If Facebook asks for a configuration, or says that one is missing:**

1. In the Meta app, open **Facebook Login for Business > Configurations** and create one.
2. Choose **User access token** as the token type.
3. Add these permissions: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`, `instagram_basic`, `instagram_content_publish`, `business_management`.
4. Copy the configuration ID into `.env` as `META_LOGIN_CONFIG_ID`, restart Page Scheduler and connect again.

Leave `META_LOGIN_CONFIG_ID` empty if the login works without it.

## 6. Set your daily times

Click **Set times** next to a page and enter times like `09:00, 13:00, 18:30`. They use the time zone from `.env`.

## 7. Publish the Meta app

Until the app is published, posts made through it can only be seen by people who have a role on it. Your followers won't see them.

1. Open **App settings > Basic** and add your **Privacy policy URL**. Save.
2. Open **Publish** in the left menu. The page lists anything that is still missing.
3. Click **Publish**.

When we checked, the privacy policy was the only thing listed. Meta's documentation also mentions an app icon (512 to 1024 pixels), a data deletion address, and a data protection contact if you do business in the European Union. If the page asks for any of these, you will find the fields in **App settings > Basic**.

## 8. Make a test post

1. In Page Scheduler, add a photo and a short caption, and tick one page.
2. Facebook and Instagram are both ticked at the start. Keep both to test both, or untick the one you don't want. If the page has no linked Instagram, untick Instagram.
3. Choose **Pick a time**, set it a few minutes from now and click **Schedule post**.
4. Wait until it shows **Posted**. With both ticked, you get one line for Facebook and one for Instagram.
5. Open the page in a private browser window, where you are not logged in. If you can see the post there, everyone can.

Then do the same with a short vertical video.

## Reconnecting later

You may have to connect again after you change your Facebook password, remove the app from your Facebook settings, or add a new page. Posts then fail with a message about the access token.

The normal login stops working from `localhost` once the Meta app is published. You have two ways around that:

**Paste a token**

1. Open Meta's [Graph API Explorer](https://developers.facebook.com/tools/explorer/) and choose your app under **Meta App** in the upper right.
2. Choose a user token, add the six permissions from step 5, create the token and confirm in the Facebook window.
3. Copy the token. In Page Scheduler, click **Reconnect**, open **The login doesn't work? Paste a token instead**, paste it and click **Use this token**.

**Use a public https address.** If you run the app on a server with its own address, the normal login keeps working. See step 4.

Your daily times and scheduled posts stay as they are either way.

## If something goes wrong

- **Facebook returned no pages.** Connect again and tick the pages in the Facebook window. Check that your account has full access to them.
- **A page shows "No Instagram linked".** Make the Instagram account professional, link it to the page in the page's settings, then reconnect.
- **Instagram posts fail with a permission error, and you got your page role through Business Manager** (a business portfolio). Meta's documentation says the app then also needs `ads_management` and `ads_read` for Instagram. Page Scheduler doesn't ask for them by itself. Add them in the same Instagram permission list as in step 2, create a configuration that includes them (step 5), and connect again.
- **Images fail on Instagram, but reels work.** Instagram only takes images from a public link. Without `PUBLIC_BASE_URL`, the app uses the link of an unpublished photo on your Facebook Page. Meta's documentation doesn't confirm this way. The documented way is to run the app on a public https address and set `PUBLIC_BASE_URL`.
- **"Insecure login" or a redirect error.** Either the Meta app is already published and you are on `localhost`, or `REDIRECT_URI` doesn't match what is saved in the Meta app.

## Not confirmed yet

These points are not settled by Meta's documentation, and we haven't tested them:

- Whether a new app asks for a configuration at login. Step 5 covers both cases.
- Whether Meta asks for more than a privacy policy when you click **Publish**.
- Whether test posts made before publishing become visible to everyone afterwards. Meta's documentation suggests that they do, so delete the ones you don't want to keep.
- Whether you can switch a published app back to unpublished to log in from `localhost` again.
- Whether a pasted token from the Graph API Explorer works once the app is published. It should for your own pages, but Meta's documentation warns that a published app may be refused permissions that haven't been through App Review.
- Whether Instagram always accepts images through an unpublished Facebook photo. See "If something goes wrong".
- How long the connection lasts. Meta's documentation gives page tokens no fixed end date, but says they can stop working under certain conditions.

## About ads

This app doesn't run ads. If you want to build that yourself, Meta's documentation says the Marketing API works for your own ad account with `ads_management` and `ads_read` on Standard Access, without App Review. The rate limits are low at that level. Both permissions are in the same Instagram permission list as in step 2.

## Where this comes from

- [Create an app](https://developers.facebook.com/docs/development/create-an-app/)
- [Pages use case, with what publishing needs](https://developers.facebook.com/documentation/development/create-an-app/pages-use-case)
- [App modes and who sees test posts](https://developers.facebook.com/docs/development/build-and-test/app-modes/)
- [Access levels](https://developers.facebook.com/docs/graph-api/overview/access-levels/)
- [Localhost addresses during development](https://developers.facebook.com/blog/post/2018/06/08/enforce-https-facebook-login/)
- [Facebook Login for Business](https://developers.facebook.com/docs/facebook-login/facebook-login-for-business/)
- [Instagram publishing](https://developers.facebook.com/docs/instagram-platform/content-publishing/)
- [Marketing API access](https://developers.facebook.com/docs/marketing-api/get-started/authorization/)
