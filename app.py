import os

from src import create_app

app = create_app()

if __name__ == '__main__':
    # Local development only; production runs under gunicorn (see gunicorn.conf.py).
    # The debugger runs any code typed into its error page, so it stays off unless asked for.
    debug = os.environ.get('FLASK_DEBUG', '').strip().lower() in ('1', 'true', 'yes', 'on')
    app.run(host='127.0.0.1' if debug else '0.0.0.0', port=5000, debug=debug)
