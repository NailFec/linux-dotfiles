return {
    {
        -- LazyVim's markdown extra runs markdownlint-cli2 and shows MD013, MD033, … as yellow diagnostics.
        "mfussenegger/nvim-lint",
        opts = {
            linters_by_ft = {
                markdown = {},
                ["markdown.mdx"] = {},
            },
        },
    },
}
