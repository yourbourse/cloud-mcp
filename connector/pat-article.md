---
article: kba_5bnnm
title: API Authentication
path: /en/articles/8941954
updated: 2026-11-17
taken: 2026-11-18
how: the text, the bold labels and the links in the article's order; images dropped, links kept as paths only
---

## Adding a new personal access token

The first step to granting access to the API is to obtain a Personal Access Token (PAT).

To do this, log in to the Your Bourse Cloud using your regular Your Bourse account and click on your login email address in the top right corner of the screen.

Then select the **Personal access tokens** menu item from the dropdown menu or navigate to **User Management** and click **Manage** next to the client.

Next, click the **Generate new token** button located in the top right corner of the section.

On the new page, the name, the roles and the expiration date should be specified:

- **Name**. Token name (letters, numbers and special characters are permitted).
- **Roles**. The roles the token carries. The list shows only the roles your user holds. If the role you need is missing, it must first be given to your user: a user who may edit users opens **User Management**, clicks **Manage** next to your user, selects **Modify roles** and adds it. The role needs both the permissions and the components the token should reach, see the [Role Management](/en/articles/8427010) article for more details. Type the first few letters of the role name and select the desired role(s) from the list.
- **Expiration**. The date when the token expires.

Once this is done, click **Generate** and copy the token from the new page.

> **Warning**: You will not be able to see the generated token again after closing the page.

> **Note**: The token keeps the roles chosen when it was generated. A change inside one of those roles, to its permissions or components, reaches the token within about 10 minutes. A role given to your user later does not reach the token: to use that role, generate a new token with it.

## Authorizing in Your Bourse API

Upon copying the issued token, click the **API** hyperlink in the header of the Your Bourse Cloud interface.

One the page that opens, one needs to choose between two API features: **Configuration API** and **Reporting API**. The first type of API handles configuration, while the second allows you to work with reports. See the [REST API Reporting & Configuration subsection](/en/articles/8962754#rest_api_reporting_configuration) for more details.

Let’s take the Configuration API as an example.

A new page will open with the Swagger UI. To access the commands, you need to authorise first.

In order to authorize, please click the **Authorize** button at the top right corner of the section. On the new popup window, paste the previously copied token as *Bearer XXXX* where *XXXX* is the token value. The button **Authorize** should be pressed.

The authorisation to the YourBourse API now is finished.

## Revoking a token

An entry for the created token will appear on the **Personal access tokens** page at the Your Bourse Cloud portal. To access this page, click on your login email address in the top right corner of the screen, then select the **Personal access tokens** menu item from the dropdown menu.

To terminate a token before its expiration, click the **Manage** button in the corresponding row and select **Revoke**, then confirm the action in the pop-up dialog.
