# Request: read one Teams channel for the Shift Handover app

## Message to send to your manager

> Our Shift Handover app needs to read the Teams channel where we work on incidents. It will show what was done
> last time next to each open ticket. It only reads, it cannot post, change or delete anything. The smallest
> permission for this is `ChannelMessage.Read.Group` for our team only, which a team owner can accept.
> We also need IT to create an app registration for it. Can you approve this?

## What the app does with the messages

- Reads the posts and replies of **one channel**: the text, who wrote it and when.
- Shows the threads that are about an open ticket, or about one like it.
- Keeps them in memory for 5 minutes. It does not save them to a file or send them anywhere else.
- **Please note:** everyone who can open the app can read the threads it shows, also people who are not members
  of the team.

## Which permission

| | Permission (application) | What it can read | Who accepts it |
|---|---|---|---|
| **Ask for this** | `ChannelMessage.Read.Group` (resource-specific consent) | The channels of the one team it is added to. Private and shared channels are not included | A team owner, when adding the app to the team |
| Only if the first is not allowed | `ChannelMessage.Read.All` | The channel messages of every team in the company | A Microsoft 365 admin. Microsoft may also ask for its "protected API" request form |

The first one covers all standard channels of that team. The app reads only the channel you set.

## Steps for IT and the team owner

1. Microsoft Entra admin center, **App registrations**, **New registration** (this company only).
   Note the **Application (client) ID**.
2. In that registration, **Certificates & secrets**, **New client secret**. The secret value goes only into the
   `.env` file on the computer that runs the app. Do not send it by chat or email.
3. Make a Teams app for it (Teams Developer Portal, or a manifest file, version 1.12 or later) that has:

   ```json
   "webApplicationInfo": { "id": "<Application (client) ID>", "resource": "https://RscBasedStoreApp" },
   "authorization": { "permissions": { "resourceSpecific": [
     { "name": "ChannelMessage.Read.Group", "type": "Application" }
   ] } }
   ```

4. The team owner uploads the app to the team and accepts the permission. The company must allow uploading
   custom apps.

## After it is approved

1. In `.env`, set these (the link comes from the channel's menu in Teams, "Get link to channel"):

   ```
   TEAMS_CHANNEL_LINK="paste the link here"
   TEAMS_CLIENT_ID=
   TEAMS_CLIENT_SECRET=
   TEAMS_FILE=
   ```

2. Test the connection. It should answer `OK: ... threads read from the channel.`

   ```
   .\.venv\Scripts\python.exe -m app.teams
   ```

3. Start the app again.

## Microsoft's pages

- [Resource-specific consent](https://learn.microsoft.com/en-us/microsoftteams/platform/graph-api/rsc/resource-specific-consent)
- [Declaring the permission in the app manifest](https://learn.microsoft.com/en-us/microsoftteams/platform/graph-api/rsc/declare-resource-specific-consent-requirements)
- [List channel messages](https://learn.microsoft.com/en-us/graph/api/channel-list-messages?view=graph-rest-1.0)
