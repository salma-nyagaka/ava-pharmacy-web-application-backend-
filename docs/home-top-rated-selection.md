# Temporary homepage selection

The homepage uses the active CMS block with key `home_top_rated`. Its
`content.product_slugs` array controls which products appear and their order.
The `products/featured/?collection=home_top_rated` API returns these products
with their real catalog prices, images, availability, and customer ratings.
Products do not need reviews to appear in this editorial selection; no ratings
or reviews are created. Inactive products and prescription products are excluded.

The initial eight products and image source references are recorded in
`home-top-rated-selection.json`. Apply the selection to an environment with the
matching catalog using:

```sh
python manage.py curate_home_top_rated --download-images
```

Without `--download-images`, the command requires the photos to already exist in
the environment's media storage. It updates the selected product and SKU images
and the CMS block. It does not change prices, stock quantities, or reviews.
Later edits can be made through the existing CMS admin using the same block key.
