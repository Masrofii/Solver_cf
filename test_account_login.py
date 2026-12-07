import asyncio
from patchright.async_api import async_playwright

async def inspect_trial():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        resps = []
        page.on('response', lambda r: resps.append((r.status, r.url)) if 'gologin' in r.url else None)
        await page.goto('https://app.gologin.com/login')
        await asyncio.sleep(2)
        await page.fill('input[name="email"]', 'm9c0gbm0hf2@tanpony.com')
        await page.fill('input[name="password"]', 'Gl_Y_r-F5GZmm_ZYEThFtB4pQ')
        await page.locator('#btn-submit').first.click()
        await asyncio.sleep(6)
        print('Post login URL:', page.url)
        text = await page.evaluate('() => document.body.innerText')
        print('Page snippet:', text[:400].replace('\n', ' '))
        for st, u in resps:
            if 'proxy' in u or 'billing' in u or 'plan' in u or 'subscription' in u or 'user' in u:
                print('Relevant API:', st, u)
        await browser.close()

if __name__ == '__main__':
    asyncio.run(inspect_trial())
