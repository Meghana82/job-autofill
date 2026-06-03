# Deploy to Railway (free, 5 minutes)

## 1. Push to GitHub

```bash
cd job-autofill
git init
git add .
git commit -m "initial commit"
# Create a new repo on github.com, then:
git remote add origin https://github.com/YOUR_USERNAME/job-autofill.git
git push -u origin main
```

## 2. Deploy on Railway

1. Go to https://railway.app → **New Project → Deploy from GitHub repo**
2. Select your `job-autofill` repo
3. Railway detects the Dockerfile automatically — click **Deploy**

## 3. Set environment variables (Railway dashboard → Variables tab)

| Key | Value |
|---|---|
| `ANTHROPIC_API_KEY` | `sk-ant-...` your key |
| `ACCESS_PIN` | any PIN you want (e.g. `4829`) — share this with your friend |
| `FLASK_SECRET` | any random string (e.g. `aBcXyZ123`) |

Click **Redeploy** after saving variables.

## 4. Get your public URL

Railway → your project → **Settings → Domains** → copy the `*.railway.app` URL.
Share that URL + the PIN with your friend.

---

## What your friend needs to do

1. Open the URL in any browser
2. Enter the PIN
3. Upload their `profile.json` (they fill in `profile.example.json` from the repo)
4. Optionally upload their `resume.pdf`
5. Paste a job application URL → click **Start**
6. Review the filled draft → click **Approve & Submit**
