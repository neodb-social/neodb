# **Manage Accounts**
Here is a list of things you can do to manage user accounts. Make sure to replace <span style="color:orange">[USERNAME]</span> accordingly. Usernames are case-sensitive.

Toggling an account is an on/off function. So use the same command to make someone admin/staff/active and to undo it.

---

## **List accounts**
List all accounts on your instance.
```
docker compose --profile production run --rm shell neodb-manage user --list
```
> **NOTE:** This shows sensitive information like the e-mail address and the fediverse account.

---

## **Create invitation code**
Enable **Invite Only** in Site Settings > Access to require an invite code when creating an account. This is how you can create a code.
```
docker compose --profile production run --rm shell neodb-manage invite --create
```


---

## **Create admin account**
Create an admin account step by step. If you already have an account and want to make it an admin, skip to the next section.
```
docker compose --profile production run --rm shell neodb-manage createsuperuser
```

NeoDB has no password login: the account created this way logs in with a verification code sent to its email address, so `NEODB_EMAIL_URL` must be configured in `.env` before creating the first admin. Afterward, email delivery can be managed in Site Settings > Access. The command will refuse to run without email login configured. Any password entered at the prompt is not used.

Alternatively, set `NEODB_ADMIN_HANDLES` in `.env` to auto-promote users to superuser when they register with a matching handle:
```
NEODB_ADMIN_HANDLES=mastodon:user@mastodon.social,email:admin@example.com
```
Supported types: `mastodon`, `email`, `bluesky`, `threads`. The format is `type:handle`.

---

## **Toggle admin status for an existing account**
```
docker compose --profile production run --rm shell neodb-manage user --super [USERNAME]
```
> **NOTE:** Be careful with this. An admin can change most settings and potentially break your instance.

---

## **Toggle staff status for an existing account**
A staff account can manually merge entries that have already been marked by users. There is also an option on each entry to restrict further editing to staff members only.
```
docker compose --profile production run --rm shell neodb-manage user --staff [USERNAME]
```
> **NOTE:** A user account can be both an admin and a staff member at the same time. Admins cannot merge marked entries on their own; to do so, make the admin account a staff member too.

---

## **Deactivate / activate account**
If a user misbehaves, you can deactivate their account. When you deactivate an account, its email address remains reserved, preventing the user from creating a new account with the same address (effectively a ban).
```
docker compose --profile production run --rm shell neodb-manage user --active [USERNAME]
```

---

## **Delete account / remote identity**
Make sure that `takahe-stator` and `neodb-worker` containers are running to complete the deletion.

By username:
```
docker compose --profile production run --rm shell neodb-manage user --delete [USERNAME]
```
By remote identity:
```
docker compose --profile production run --rm shell neodb-manage user --delete [USERNAME]@remote.instance
```
> **NOTE:** You can't undo this unless you restore a backup of your instance, which also reverts any changes made since the backup.

<br>
